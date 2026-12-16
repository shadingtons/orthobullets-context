"""Use the desktop credential store for each Anki profile's refresh token."""
import ctypes as c
from ctypes import wintypes
from hashlib import sha256
import sys

from .ask_rahvan_keychain import RefreshTokenStore, SessionStorageError

SERVICE = "ai.rahvan.anki.ask-rahvan"


def session_store(profile):
    if not profile:
        return None
    if sys.platform == "darwin":
        return RefreshTokenStore(profile)
    if sys.platform == "win32":
        return WindowsCredentialStore(profile)
    if sys.platform.startswith("linux"):
        return LinuxSecretStore(profile)
    return None


class Credential(c.Structure):
    _fields_ = [
        ("flags", wintypes.DWORD),
        ("type", wintypes.DWORD),
        ("target_name", wintypes.LPWSTR),
        ("comment", wintypes.LPWSTR),
        ("last_written", wintypes.FILETIME),
        ("blob_size", wintypes.DWORD),
        ("blob", c.POINTER(c.c_ubyte)),
        ("persist", wintypes.DWORD),
        ("attribute_count", wintypes.DWORD),
        ("attributes", c.c_void_p),
        ("target_alias", wintypes.LPWSTR),
        ("username", wintypes.LPWSTR),
    ]


class WindowsCredentialStore:
    GENERIC = 1
    LOCAL_MACHINE = 2
    NOT_FOUND = 1168

    def __init__(self, profile):
        self.target = SERVICE + "/" + sha256(profile.encode("utf-8")).hexdigest()

    @staticmethod
    def _api():
        api = c.WinDLL("Advapi32.dll", use_last_error=True)
        credential = c.POINTER(Credential)
        api.CredReadW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, c.POINTER(credential))
        api.CredReadW.restype = wintypes.BOOL
        api.CredWriteW.argtypes = (credential, wintypes.DWORD)
        api.CredWriteW.restype = wintypes.BOOL
        api.CredDeleteW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
        api.CredDeleteW.restype = wintypes.BOOL
        api.CredFree.argtypes = (c.c_void_p,)
        api.CredFree.restype = None
        return api

    @staticmethod
    def _error():
        return SessionStorageError("Could not access the saved Rahvan sign-in in Windows Credential Manager.")

    def read(self):
        api = self._api()
        item = c.POINTER(Credential)()
        if not api.CredReadW(self.target, self.GENERIC, 0, c.byref(item)):
            if c.get_last_error() == self.NOT_FOUND:
                return ""
            raise self._error()
        try:
            return c.string_at(item.contents.blob, item.contents.blob_size).decode("ascii")
        except UnicodeError:
            raise self._error() from None
        finally:
            api.CredFree(item)

    def write(self, token):
        api = self._api()
        value = (c.c_ubyte * len(token)).from_buffer_copy(token.encode("ascii"))
        item = Credential(type=self.GENERIC, target_name=self.target, blob_size=len(value),
                          blob=value, persist=self.LOCAL_MACHINE, username="Rahvan")
        if not api.CredWriteW(c.byref(item), 0):
            raise self._error()

    def clear(self):
        api = self._api()
        if not api.CredDeleteW(self.target, self.GENERIC, 0) and c.get_last_error() != self.NOT_FOUND:
            raise self._error()


class LinuxSecretStore:
    def __init__(self, profile):
        self.profile = sha256(profile.encode("utf-8")).hexdigest().encode("ascii")

    @staticmethod
    def _api():
        try:
            api = c.CDLL("libsecret-1.so.0")
        except OSError:
            raise SessionStorageError(
                "Install libsecret and unlock your Linux desktop keyring to save your Rahvan sign-in."
            ) from None
        ptr, integer, string = c.c_void_p, c.c_int, c.c_char_p
        error = c.POINTER(ptr)
        api.secret_schema_new.argtypes = (string, integer)
        api.secret_schema_new.restype = ptr
        api.secret_schema_unref.argtypes = (ptr,)
        api.secret_schema_unref.restype = None
        api.secret_password_lookup_sync.argtypes = (ptr, ptr, error)
        api.secret_password_lookup_sync.restype = ptr
        api.secret_password_store_sync.argtypes = (ptr, string, string, string, ptr, error)
        api.secret_password_store_sync.restype = integer
        api.secret_password_clear_sync.argtypes = (ptr, ptr, error)
        api.secret_password_clear_sync.restype = integer
        api.secret_password_free.argtypes = (ptr,)
        api.secret_password_free.restype = None
        api.g_error_free.argtypes = (ptr,)
        api.g_error_free.restype = None
        return api

    def _use(self, operation, *args):
        api = self._api()
        # Both the schema flag and SECRET_SCHEMA_ATTRIBUTE_STRING are zero.
        attribute = c.c_char_p(b"anki-profile")
        schema = api.secret_schema_new(SERVICE.encode("ascii"), 0, attribute, c.c_int(0), None)
        error = c.c_void_p()
        try:
            result = getattr(api, "secret_password_" + operation + "_sync")(
                schema, *args, None, c.byref(error), attribute, c.c_char_p(self.profile), None,
            )
            if error.value:
                api.g_error_free(error)
                raise SessionStorageError("Could not access the saved Rahvan sign-in in your Linux desktop keyring.")
            if operation == "lookup":
                if not result:
                    return ""
                try:
                    return c.string_at(result).decode("ascii")
                except UnicodeError:
                    raise SessionStorageError("Could not read the saved Rahvan sign-in.") from None
                finally:
                    api.secret_password_free(result)
            return result
        finally:
            api.secret_schema_unref(schema)

    def read(self):
        return self._use("lookup")

    def write(self, token):
        if not self._use("store", b"default", b"Ask Rahvan for Anki", token.encode("ascii")):
            raise SessionStorageError("Could not save the Rahvan sign-in in your Linux desktop keyring.")

    def clear(self):
        self._use("clear")
