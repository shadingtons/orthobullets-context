"""Ask Rahvan's native reviewer panel. Study content is read on Send."""
from __future__ import annotations

import base64
import html
import json
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from weakref import WeakValueDictionary
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import urlsplit

import aqt
import aqt.qt as qt

from .ask_rahvan_session_store import SessionStorageError, session_store

SITE = "https://rahvan.ai"
SUPABASE = "https://ygnidgtvllbxwgnbecwh.supabase.co"
PUBLISHABLE_KEY = "sb_publishable_-LVrW0w242CihSy3WJq43Q_PXSpdNfU"

# Work with the actual reviewer DOM and capture image pixels via Qt. Reading
# the original media files could silently bypass image-occlusion masks.
CARD_CONTEXT_SCRIPT = """
(() => {
  const root = document.querySelector('#qa');
  if (!root) return null;
  const viewport = [innerWidth, innerHeight];
  const ignore = 'script,style,template,noscript,.obctx-card-bar,#obctx-card-bar,[aria-hidden="true"]';
  const intersects = r => r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight;
  function visible(node) {
    if (!node || node.closest(ignore)) return false;
    for (let el = node; el && root.contains(el); el = el.parentElement) {
      const style = getComputedStyle(el);
      if (style.visibility !== 'visible' || style.display === 'none' || Number(style.opacity) === 0 ||
          style.contentVisibility === 'hidden') return false;
    }
    return true;
  }
  function visibleBounds(rect, node) {
    const bounds = [Math.max(0, rect.left), Math.max(0, rect.top),
      Math.min(innerWidth, rect.right), Math.min(innerHeight, rect.bottom)];
    for (let el = node; el; el = el.parentElement) {
      const style = getComputedStyle(el);
      const parent = el.getBoundingClientRect();
      if (/^(hidden|clip|scroll|auto)$/.test(style.overflowX)) {
        bounds[0] = Math.max(bounds[0], parent.left);
        bounds[2] = Math.min(bounds[2], parent.right);
      }
      if (/^(hidden|clip|scroll|auto)$/.test(style.overflowY)) {
        bounds[1] = Math.max(bounds[1], parent.top);
        bounds[3] = Math.min(bounds[3], parent.bottom);
      }
      if (el === root) break;
    }
    return bounds;
  }

  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const fragments = [];
  const range = document.createRange();
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.textContent.trim() || !visible(node.parentElement)) continue;
    range.selectNodeContents(node);
    if (Array.from(range.getClientRects()).some(r => {
      if (!intersects(r)) return false;
      const [left, top, right, bottom] = visibleBounds(r, node.parentElement);
      return right - left > 0.5 && bottom - top > 0.5;
    })) {
      fragments.push(node.textContent.trim());
    }
    if (fragments.join(' ').length >= 5000) break;
  }
  const images = [];
  let visibleImages = 0;
  const nodes = root.querySelectorAll('img, canvas, svg');
  for (const node of nodes) {
    if (!visible(node) || node.closest('a.replay-button')) continue;
    const r = node.getBoundingClientRect();
    if (r.width < 64 || r.height < 48) continue;
    visibleImages++;
    if (!intersects(r)) continue;
    const bounds = visibleBounds(r, node.parentElement);
    const [l,t,right,bottom] = bounds;
    if (right-l < 48 || bottom-t < 34) continue;
    images.push({rect: bounds, clipped: l-r.left > 2 || t-r.top > 2 || r.right-right > 2 || r.bottom-bottom > 2});
  }
  const area = img => (img.rect[2] - img.rect[0]) * (img.rect[3] - img.rect[1]);
  images.sort((a,b) => area(b)-area(a));
  const distinct = [];
  for (const image of images) {
    const a = image.rect;
    if (distinct.some(({rect:b}) => a[0] >= b[0]-2 && a[1] >= b[1]-2 && a[2] <= b[2]+2 && a[3] <= b[3]+2)) continue;
    distinct.push(image);
  }
  return {
    text: fragments.join(' ').slice(0, 5000),
    viewport,
    images: distinct.slice(0, 2),
    hasImages: visibleImages > 0,
    additional: distinct.length > 2,
    hasAudio: !!root.querySelector('audio,video,.replay-button,.soundLink'),
  };
})()
"""


class ServiceError(Exception):
    def __init__(self, message, status=0, code=""):
        super().__init__(message)
        self.status = status
        self.code = code


class SessionEnded(ServiceError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post(url, data, headers=None):
    request = Request(url, data=json.dumps(data).encode("utf-8"), method="POST",
                      headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with build_opener(NoRedirect).open(request, timeout=35) as response:
            return None if response.status == 204 else json.load(response)
    except HTTPError as error:
        try:
            result = json.loads(error.read(8192))
        except (ValueError, OSError):
            result = {}
        message = result.get("error") if isinstance(result, dict) else ""
        code = result.get("error_code", result.get("code", "")) if isinstance(result, dict) else ""
        raise ServiceError(message or "Rahvan could not complete the request. Try again.",
                           error.code, code) from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise ServiceError("Could not reach Rahvan. Check your connection and try again.") from None


def authenticate(email, password):
    try:
        result = post(SUPABASE + "/auth/v1/token?grant_type=password",
                      {"email": email, "password": password}, {"apikey": PUBLISHABLE_KEY})
    except ServiceError as error:
        if error.status in (400, 401, 403, 422):
            raise ServiceError("Sign-in failed. Check your Rahvan email and password.") from None
        raise
    return result


class RahvanSession:
    def __init__(self, profile):
        self.store = session_store(profile)
        self.saved = False
        self.lock = Lock()
        self.loaded = False
        self.refresh = ""
        self.access = ""
        self.expires = 0
        self.storage_warning = ""

    def restore(self):
        with self.lock:
            if not self.loaded:
                self.loaded = True
                if self.store is not None:
                    self.saved = None
                    self.refresh = self.store.read()
                    self.saved = bool(self.refresh)

    def _accept(self, result, persist=True):
        if not isinstance(result, dict):
            raise ServiceError("Could not start a Rahvan session.")
        access, refresh, lifetime = (result.get(key) for key in ("access_token", "refresh_token", "expires_in"))
        if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh.isascii()
                and refresh and type(lifetime) is int and lifetime > 0):
            raise ServiceError("Could not start a Rahvan session.")
        self.access, self.refresh = access, refresh
        self.expires = monotonic() + lifetime
        self.loaded = True
        if persist and self.store is not None:
            try:
                self.store.write(refresh)
            except SessionStorageError:
                self.storage_warning = "Signed in for this Anki session. Your credential store could not save it."
            else:
                self.saved = True
                self.storage_warning = ""

    def sign_in(self, email, password):
        with self.lock:
            self._accept(authenticate(email, password))

    def _clear(self):
        self.access = self.refresh = self.storage_warning = ""
        self.expires = 0
        self.loaded = True
        if self.saved is not False:
            try:
                self.store.clear()
            except SessionStorageError:
                self.storage_warning = "Signed out here. Your credential store could not remove the saved sign-in."
            else:
                self.saved = False

    def sign_out(self):
        with self.lock:
            try:
                if self.refresh and (not self.access or monotonic() >= self.expires - 30):
                    self._renew(persist=False)
            except SessionEnded:
                return
            except ServiceError:
                self._clear()
                raise ServiceError("Signed out on this device. Rahvan could not confirm server sign-out.") from None
            access = self.access
            self._clear()
            if access:
                try:
                    post(SUPABASE + "/auth/v1/logout?scope=local", {},
                         {"apikey": PUBLISHABLE_KEY, "Authorization": "Bearer " + access})
                except ServiceError as error:
                    if error.code != "session_not_found":
                        raise ServiceError(
                            "Signed out on this device. Rahvan could not confirm server sign-out."
                        ) from None

    def _renew(self, persist=True):
        try:
            result = post(SUPABASE + "/auth/v1/token?grant_type=refresh_token",
                          {"refresh_token": self.refresh}, {"apikey": PUBLISHABLE_KEY})
        except ServiceError as error:
            if error.code in ("refresh_token_not_found", "refresh_token_already_used", "session_not_found",
                              "session_expired", "user_not_found", "user_banned"):
                self._clear()
                raise SessionEnded("Your Rahvan session ended. Sign in again to continue.") from None
            raise ServiceError("Could not renew your Rahvan session. Try again.") from None
        self._accept(result, persist=persist)

    def ask(self, payload):
        self.restore()
        with self.lock:
            url = SITE + "/api/ask-rahvan"
            if not self.refresh:
                return post(url, payload)
            if not self.access or monotonic() >= self.expires - 30:
                self._renew()
            try:
                return post(url, payload, {"Authorization": "Bearer " + self.access})
            except ServiceError as error:
                if error.status != 401:
                    raise
            self._renew()
            return post(url, payload, {"Authorization": "Bearer " + self.access})


_sessions = WeakValueDictionary()


def image_data(pixmap, rect, viewport):
    if pixmap.isNull() or len(viewport) != 2 or min(viewport) <= 0:
        return ""
    # The DOM reports CSS pixels. Using the viewport gives the rendered
    # pixel scale at both fractional zoom and native display scaling.
    scale = [pixmap.width() / viewport[0], pixmap.height() / viewport[1]]
    left, top, right, bottom = (round(float(value) * scale[index % 2])
                                for index, value in enumerate(rect))
    if right <= left or bottom <= top:
        return ""
    image = pixmap.copy(qt.QRect(left, top, right - left, bottom - top)).toImage()
    if image.isNull():
        return ""
    sample = image.scaled(8, 8, qt.Qt.AspectRatioMode.IgnoreAspectRatio,
                          qt.Qt.TransformationMode.SmoothTransformation)
    tones = {sample.pixelColor(x, y).rgb() for x in range(8) for y in range(8)}
    if len(tones) == 1:
        tone = sample.pixelColor(0, 0)
        gray = max(tone.red(), tone.green(), tone.blue()) - min(tone.red(), tone.green(), tone.blue()) < 4
        if gray and (tone.red() < 36 or tone.red() > 235):
            return ""
    if max(image.width(), image.height()) > 1440:
        image = image.scaled(1440, 1440, qt.Qt.AspectRatioMode.KeepAspectRatio,
                             qt.Qt.TransformationMode.SmoothTransformation)
    buffer = qt.QBuffer()
    buffer.open(qt.QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "JPEG", 88):
        return ""
    encoded = base64.b64encode(bytes(buffer.data())).decode("ascii")
    return "data:image/jpeg;base64," + encoded if len(encoded) < 830000 else ""


def current_card():
    window = aqt.mw
    reviewer = getattr(window, "reviewer", None)
    if getattr(window, "state", "") != "review" or reviewer is None:
        return None, None
    return reviewer, getattr(reviewer, "card", None)


class Composer(qt.QTextEdit):
    submitted = qt.pyqtSignal()

    def keyPressEvent(self, event):
        if event.key() in (qt.Qt.Key.Key_Return, qt.Qt.Key.Key_Enter) and not (
            event.modifiers() & qt.Qt.KeyboardModifier.ShiftModifier
        ):
            self.submitted.emit()
            return
        super().keyPressEvent(event)


class AskPanel:
    def __init__(self, window):
        self.window = window
        self.card_id = None
        self.history = []
        self.generation = 0
        profile = str(Path(window.pm.profileFolder(create=False)).resolve()) if window.pm.name else ""
        self.session = _sessions.get(profile)
        if self.session is None:
            self.session = _sessions[profile] = RahvanSession(profile)
        self.sign_in_pending = False
        self.sized = False
        self.last_attachment = None
        self.dock = qt.QDockWidget("Ask Rahvan", window)
        self.dock.setObjectName("rahvanAskDock")
        self.dock.setAllowedAreas(qt.Qt.DockWidgetArea.LeftDockWidgetArea | qt.Qt.DockWidgetArea.RightDockWidgetArea)
        title_handle = qt.QWidget(self.dock)
        title_handle.setFixedHeight(0)
        self.dock.setTitleBarWidget(title_handle)
        body = qt.QWidget(self.dock)
        body.setObjectName("rahvanAskBody")
        body.setMinimumWidth(296)
        layout = qt.QVBoxLayout(body)
        layout.setContentsMargins(14, 13, 14, 11)
        layout.setSpacing(10)

        heading = qt.QHBoxLayout()
        title = qt.QLabel("Ask Rahvan", body)
        title.setObjectName("rahvanAskTitle")
        heading.addWidget(title)
        heading.addStretch()
        self.login = qt.QPushButton("Sign in", body)
        self.login.setObjectName("rahvanAskLogin")
        self.login.clicked.connect(self.sign_in)
        heading.addWidget(self.login)
        close_button = qt.QToolButton(body)
        close_button.setObjectName("rahvanAskClose")
        close_button.setText("×")
        close_button.setAccessibleName("Close Ask Rahvan")
        close_button.clicked.connect(self.dock.hide)
        heading.addWidget(close_button)
        layout.addLayout(heading)

        self.transcript = qt.QTextBrowser(body)
        self.transcript.setObjectName("rahvanAskTranscript")
        self.transcript.setOpenLinks(False)
        self.transcript.anchorClicked.connect(self.open_link)
        self.transcript.setAccessibleName("Ask Rahvan answers")
        layout.addWidget(self.transcript, 1)

        self.status = qt.QLabel(body)
        self.status.setObjectName("rahvanAskStatus")
        self.status.setWordWrap(True)
        self.status.hide()
        layout.addWidget(self.status)

        composer = qt.QFrame(body)
        composer.setObjectName("rahvanAskComposer")
        form = qt.QVBoxLayout(composer)
        form.setContentsMargins(8, 7, 8, 8)
        form.setSpacing(5)
        self.question = Composer(composer)
        self.question.setObjectName("rahvanAskQuestion")
        self.question.setAcceptRichText(False)
        self.question.setPlaceholderText("Ask a question or follow up…")
        self.question.setAccessibleName("Question for Rahvan")
        self.question.setFixedHeight(66)
        self.question.submitted.connect(self.send)
        form.addWidget(self.question)

        tools = qt.QHBoxLayout()
        self.attachment = qt.QToolButton(composer)
        self.attachment.setObjectName("rahvanAskAttachment")
        self.attachment.setAccessibleName("Card attachment preview and options")
        self.attachment.setPopupMode(qt.QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.attachment.setToolTip("Click to preview the attachment, or use the menu to change it.")
        self.attachment.clicked.connect(self.preview_attachment)
        menu = qt.QMenu(self.attachment)
        self.attach = menu.addAction("Include visible card")
        self.attach.setCheckable(True)
        self.attach.setChecked(True)
        self.attach.toggled.connect(self.update_attachment_label)
        menu.addAction("Preview current view", self.preview_current)
        self.attachment.setMenu(menu)
        tools.addWidget(self.attachment)
        tools.addStretch()
        self.submit = qt.QPushButton("Send", composer)
        self.submit.setObjectName("rahvanAskSend")
        self.submit.clicked.connect(self.send)
        tools.addWidget(self.submit)
        form.addLayout(tools)
        layout.addWidget(composer)

        privacy = qt.QLabel('<a href="https://rahvan.ai/privacy.html">Privacy</a>', body)
        privacy.setTextFormat(qt.Qt.TextFormat.RichText)
        privacy.setOpenExternalLinks(True)
        privacy.setToolTip("Only submitted questions and the card content you choose to attach are sent to Rahvan.")
        layout.addWidget(privacy, alignment=qt.Qt.AlignmentFlag.AlignRight)
        self.dock.setWidget(body)
        self.window.addDockWidget(qt.Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.apply_theme()
        self.update_attachment_label()
        self.render()

    def apply_theme(self):
        dark = self.window.palette().window().color().lightness() < 128
        base, panel, border, text, muted, accent = (
            ("#12191e", "#1c292f", "#35474f", "#f0f7f8", "#acbec5", "#57d6de") if dark else
            ("#f7fafb", "#ffffff", "#d5e0e4", "#17272c", "#52666d", "#006d76")
        )
        self.answer_color = text
        self.answer_muted = muted
        self.answer_accent = accent
        self.answer_background = panel
        self.dock.setStyleSheet(f"""
            QWidget#rahvanAskBody {{ background: {base}; color: {text}; }}
            QLabel#rahvanAskTitle {{ color: {text}; font-size: 20px; font-weight: 700; }}
            QLabel#rahvanAskStatus {{ color: {muted}; }}
            QTextBrowser#rahvanAskTranscript {{ background: {base}; border: none; color: {text}; }}
            QFrame#rahvanAskComposer {{ background: {panel}; border: 1px solid {border}; border-radius: 10px; }}
            QTextEdit#rahvanAskQuestion {{ background: transparent; border: none; color: {text}; }}
            QToolButton#rahvanAskAttachment, QPushButton#rahvanAskLogin {{
                background: {panel}; color: {accent}; border: 1px solid {border};
                border-radius: 6px; padding: 5px 9px;
            }}
            QToolButton#rahvanAskAttachment {{ padding-right: 22px; }}
            QToolButton#rahvanAskClose {{ color: {muted}; background: transparent; border: none; font-size: 20px; }}
            QPushButton#rahvanAskSend {{
                background: #006e7c; color: white; font-weight: 600; border: 1px solid #168699;
                border-radius: 7px; padding: 6px 13px;
            }}
            QPushButton#rahvanAskSend:disabled {{ background: {panel}; color: {muted}; border-color: {border}; }}
        """)

    def set_status(self, message):
        self.status.setText(message)
        self.status.setVisible(bool(message))

    def update_attachment_label(self, *_):
        if not self.attach.isChecked():
            self.attachment.setText("Card off")
        elif self.last_attachment is None:
            self.attachment.setText("Card preview")
        else:
            context = self.last_attachment
            parts = ["Text"] if context.get("text") else []
            count = len(context.get("images", []))
            if count:
                parts.append(f"{count} image" if count == 1 else f"{count} images")
            self.attachment.setText(" · ".join(parts) if parts else "No card content")

    def reset(self, card):
        card_id = getattr(card, "id", None)
        if self.card_id == card_id:
            return
        self.generation += 1
        self.card_id = card_id
        self.history.clear()
        self.last_attachment = None
        self.question.clear()
        self.submit.setEnabled(card_id is not None)
        self.set_status("")
        self.update_attachment_label()
        self.render()

    def render(self):
        parts = []
        for index, turn in enumerate(self.history):
            outgoing = turn["role"] == "user"
            title = "You" if outgoing else "Rahvan"
            citations = {source["id"]: source for source in turn.get("citations", [])}
            source_labels = {key: f"Source {number}" for number, key in
                             enumerate((key for key in citations if key != "CARD"), 1)}
            lines = []
            for line in turn["text"].splitlines():
                line = html.escape(line)
                line = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", line)
                line = re.sub(r'\[(CARD|S\d+)\]', lambda hit: (
                    f' <a style="color:{self.answer_accent}" href="rahvan://source/{index}/{hit[1]}">'
                    f'{"Card" if hit[1] == "CARD" else source_labels[hit[1]]}</a>' if hit[1] in citations else hit[0]
                ), line)
                lines.append(line)
            content = "<br>".join(lines)
            if turn.get("cardGuide") and "CARD" in citations:
                guide = html.escape(turn["cardGuide"]).replace("\n", "<br>")
                card_link = f'<a style="color:{self.answer_accent}" href="rahvan://source/{index}/CARD">Card</a>'
                content = f'<b>On your card</b><br>{guide} {card_link}<br><br>{content}' 
            parts.append(
                f'<p style="color:{self.answer_accent};margin-top:12px"><a name="turn-{index}"></a><b>{title}</b></p>'
                f'<table width="100%" cellspacing="0" cellpadding="10" bgcolor="{self.answer_background}">'
                f'<tr><td style="color:{self.answer_color}">{content}</td></tr></table>'
            )
            if not outgoing and not turn.get("referenceSupported"):
                message = (
                    "No matching reference found." if turn.get("referenceStatus") == "none-found"
                    else "No supporting reference cited."
                )
                parts.append(f'<p style="color:{self.answer_muted}"><small>{message}</small></p>')
        if not parts:
            parts.append(f'<p style="color:{self.answer_muted}">Ask about the visible card or any study topic.</p>')
        self.transcript.setHtml("".join(parts))
        if self.history:
            self.transcript.scrollToAnchor(f"turn-{len(self.history) - 1}")

    def show(self, card):
        self.reset(card)
        self.dock.show()
        if not self.sized:
            width = min(470, max(320, round(self.window.width() * 0.33)))
            self.window.resizeDocks([self.dock], [width], qt.Qt.Orientation.Horizontal)
            self.sized = True
        self.dock.raise_()
        self.question.setFocus()

    def open_link(self, url):
        if url.scheme() == "https":
            qt.QDesktopServices.openUrl(url)
            return
        match = re.fullmatch(r"/(\d+)/(CARD|S\d+)", url.path())
        if url.scheme() != "rahvan" or url.host() != "source" or not match:
            return
        turn_index = int(match[1])
        if turn_index >= len(self.history):
            return
        turn = self.history[turn_index]
        if match[2] == "CARD":
            self.show_attachment(turn.get("attachment", {}), "Card sent with this answer")
            return
        for source in turn.get("citations", []):
            if source["id"] == match[2]:
                self.show_source(source)
                return

    def show_source(self, source):
        dialog = qt.QDialog(self.dock)
        dialog.setWindowTitle("Source evidence")
        layout = qt.QVBoxLayout(dialog)
        title = qt.QLabel(source["title"], dialog)
        title.setTextFormat(qt.Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        layout.addWidget(title)
        excerpt = qt.QTextBrowser(dialog)
        excerpt.setPlainText("\n\n".join(filter(None, [source.get("collection"), source.get("excerpt")])))
        layout.addWidget(excerpt)
        url = source.get("url")
        if isinstance(url, str) and urlsplit(url).scheme == "https":
            link = qt.QPushButton("Open source", dialog)
            link.clicked.connect(lambda: qt.QDesktopServices.openUrl(qt.QUrl(url)))
            layout.addWidget(link)
        dialog.resize(450, 240)
        dialog.exec()

    def show_attachment(self, context, title):
        dialog = qt.QDialog(self.dock)
        dialog.setWindowTitle(title)
        outer = qt.QVBoxLayout(dialog)
        scroll = qt.QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        inner = qt.QWidget(scroll)
        layout = qt.QVBoxLayout(inner)
        text = context.get("text") or "No card text attached."
        if context.get("imageNote"):
            text = context["imageNote"] + "\n\n" + text
        label = qt.QLabel(text, inner)
        label.setTextFormat(qt.Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(qt.Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(label)
        for index, data in enumerate(context.get("images", []), 1):
            _, _, encoded = data.partition(",")
            pixmap = qt.QPixmap()
            if pixmap.loadFromData(base64.b64decode(encoded)):
                image = qt.QLabel(inner)
                image.setAccessibleName(f"Captured card image {index}")
                image.setPixmap(pixmap.scaledToWidth(min(540, pixmap.width()), qt.Qt.TransformationMode.SmoothTransformation))
                layout.addWidget(image)
        scroll.setWidget(inner)
        outer.addWidget(scroll)
        dialog.resize(600, 560)
        dialog.exec()

    def preview_attachment(self):
        if self.last_attachment is not None and self.attach.isChecked():
            self.show_attachment(self.last_attachment, "Last card attachment sent")
        else:
            self.preview_current()

    def preview_current(self):
        reviewer, card = current_card()
        if not reviewer or not card:
            return
        side = "answer" if reviewer.state == "answer" else "question"
        self.capture(reviewer, card.id, side, lambda context: self.show_attachment(context, "Current card preview")
                     if context is not None else None)

    def _account_task(self, operation, progress, success):
        self.sign_in_pending = True
        self.login.setEnabled(False)
        self.set_status(progress)

        def done(future):
            if _panel is not self:
                return
            self.sign_in_pending = False
            self.login.setEnabled(True)
            self.login.setText("Sign out" if self.session.refresh else "Sign in")
            try:
                future.result()
            except (ServiceError, SessionStorageError) as error:
                self.set_status(str(error))
            else:
                self.set_status(self.session.storage_warning or success)

        self.window.taskman.run_in_background(operation, done)

    def sign_in(self):
        if self.sign_in_pending:
            return
        if self.session.refresh:
            self._account_task(self.session.sign_out, "Signing out…", "Using guest access.")
            return
        dialog = qt.QDialog(self.dock)
        dialog.setWindowTitle("Sign in to Rahvan")
        form = qt.QFormLayout(dialog)
        email = qt.QLineEdit(dialog)
        password = qt.QLineEdit(dialog)
        password.setEchoMode(qt.QLineEdit.EchoMode.Password)
        form.addRow("Rahvan email", email)
        form.addRow("Password", password)
        info = qt.QLabel('<a href="https://rahvan.ai/">Create an account or reset your password on Rahvan</a>', dialog)
        info.setOpenExternalLinks(True)
        form.addRow(info)
        buttons = qt.QDialogButtonBox(
            qt.QDialogButtonBox.StandardButton.Ok | qt.QDialogButtonBox.StandardButton.Cancel, dialog)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != qt.QDialog.DialogCode.Accepted:
            return
        address, secret = email.text().strip(), password.text()
        password.clear()
        if not address or not secret:
            self.set_status("Enter your Rahvan email and password.")
            return
        status = "Signed in to Rahvan." if self.session.store else "Signed in for this Anki session."
        self._account_task(lambda: self.session.sign_in(address, secret), "Signing in…", status)

    def capture(self, reviewer, card_id, side, callback):
        generation = self.generation

        def captured(result):
            if _panel is not self or generation != self.generation:
                return
            _, shown = current_card()
            shown_side = "answer" if reviewer.state == "answer" else "question"
            if getattr(shown, "id", None) != card_id or shown_side != side:
                callback(None)
                return
            if not isinstance(result, dict):
                callback({"side": side, "imageNote": "The card view could not be read."})
                return
            context = {"side": side, "text": result.get("text", ""), "images": []}
            boxes = result.get("images") or []
            notes = []
            if boxes:
                pixmap = reviewer.web.grab()
                for box in boxes:
                    image = image_data(pixmap, box["rect"], result["viewport"])
                    if image:
                        context["images"].append(image)
            if not context["images"] and result.get("hasImages"):
                notes.append("No readable card image was captured. Bring the figure into view.")
            elif len(context["images"]) < len(boxes):
                notes.append("A card image could not be captured.")
            if context["images"] and any(box["clipped"] for box in boxes):
                notes.append("An image is clipped to the part visible in Anki.")
            if result.get("additional"):
                notes.append("The two largest visible image areas were captured.")
            if result.get("hasAudio"):
                notes.append("Audio and video are separate from the text and image attachment.")
            if notes:
                context["imageNote"] = " ".join(notes)
            callback(context)

        reviewer.web.evalWithCallback(CARD_CONTEXT_SCRIPT, captured)

    def send(self):
        reviewer, card = current_card()
        question = self.question.toPlainText().strip()[:1600]
        if not self.submit.isEnabled() or not question or not card:
            return
        if self.sign_in_pending:
            self.set_status("Wait for the Rahvan account check to finish.")
            return
        if self.card_id != card.id:
            self.reset(card)
            return
        generation = self.generation
        side = "answer" if reviewer.state == "answer" else "question"
        include_card = self.attach.isChecked()
        self.submit.setEnabled(False)
        self.set_status("Reading the card…" if include_card else "Finding sources…")

        def ready(context):
            if context is None:
                self.submit.setEnabled(True)
                self.set_status("The card changed. Press Send to use the current view.")
                return
            self.set_status("Finding sources…")
            self.request(question, context, generation)

        if include_card:
            self.capture(reviewer, card.id, side, ready)
        else:
            ready({"side": side})

    def request(self, question, context, generation):
        history = [{"role": turn["role"], "text": turn["text"]} for turn in self.history[-8:]]
        payload = {"question": question, "card": context, "history": history}

        def done(future):
            if _panel is not self:
                return
            self.login.setText("Sign out" if self.session.refresh else "Sign in")
            if generation != self.generation:
                return
            self.submit.setEnabled(True)
            try:
                result = future.result()
            except (ServiceError, SessionStorageError) as error:
                self.set_status(str(error))
                return
            if not isinstance(result, dict) or not isinstance(result.get("answer"), str):
                self.set_status("Rahvan returned an unreadable answer. Try again.")
                return
            attachment = {**context}
            interpretation = result.get("imageStatus")
            if interpretation == "unreadable":
                attachment["imageNote"] = "Rahvan received the image but could not read it clearly."
            elif interpretation == "partial" and not attachment.get("imageNote"):
                attachment["imageNote"] = "Rahvan could read part of the image."
            self.last_attachment = attachment if any(key in context for key in ("text", "images", "imageNote")) else None
            self.update_attachment_label()
            self.history.extend([
                {"role": "user", "text": question},
                {"role": "assistant", "text": result["answer"],
                 "citations": result.get("citations", []),
                 "referenceSupported": result.get("referenceSupported", False),
                 "referenceStatus": result.get("referenceStatus"),
                 "cardGuide": result.get("cardGuide"),
                 "attachment": attachment},
            ])
            self.history[:] = self.history[-16:]
            if self.question.toPlainText().strip()[:1600] == question:
                self.question.clear()
            self.set_status(attachment.get("imageNote", "") or self.session.storage_warning)
            self.render()

        self.window.taskman.run_in_background(lambda: self.session.ask(payload), done)


_panel = None


def show():
    global _panel
    _, card = current_card()
    if card is None:
        from aqt.utils import tooltip
        tooltip("Open a review card to use Ask Rahvan.")
        return
    if _panel is None:
        _panel = AskPanel(aqt.mw)
        _panel.show(card)
        if _panel.session.store is not None:
            _panel._account_task(_panel.session.restore, "", "")
        return
    _panel.show(card)


def new_card(card):
    if _panel is not None:
        _panel.reset(card)


def close():
    global _panel
    if _panel is not None:
        _panel.dock.close()
        _panel.dock.deleteLater()
        _panel = None
