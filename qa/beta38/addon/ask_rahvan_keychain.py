"""Store Ask Rahvan refresh tokens in the macOS login Keychain."""
import ctypes as c
from hashlib import sha256
import sys


class SessionStorageError(Exception):
    pass


class RefreshTokenStore:
    def __init__(self, profile):
        self.account = sha256(profile.encode("utf-8")).hexdigest().encode("ascii")
        self.service = b"ai.rahvan.anki.ask-rahvan"
        self.identity = (len(self.service), self.service, len(self.account), self.account)

    def _api(self):
        if sys.platform != "darwin":
            raise SessionStorageError("Saved sign-in requires macOS Keychain.")
        api = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
        core = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        length, string, ptr = c.c_uint32, c.c_char_p, c.c_void_p
        identity = [ptr, length, string, length, string]
        api.SecKeychainFindGenericPassword.argtypes = identity + [
            c.POINTER(length), c.POINTER(ptr), c.POINTER(ptr),
        ]
        api.SecKeychainAddGenericPassword.argtypes = identity + [length, string, c.POINTER(ptr)]
        api.SecKeychainItemModifyAttributesAndData.argtypes = [ptr, ptr, length, string]
        api.SecKeychainItemFreeContent.argtypes = [ptr, ptr]
        api.SecKeychainItemDelete.argtypes = [ptr]
        core.CFRelease.argtypes = [ptr]
        core.CFRelease.restype = None
        return api, core

    @staticmethod
    def _check(status):
        if status:
            raise SessionStorageError("Could not access the saved Rahvan sign-in in Keychain.")

    def read(self):
        api, _ = self._api()
        size, value = c.c_uint32(), c.c_void_p()
        status = api.SecKeychainFindGenericPassword(
            None, *self.identity, c.byref(size), c.byref(value), None,
        )
        if status == -25300:  # errSecItemNotFound
            return ""
        self._check(status)
        try:
            return c.string_at(value, size.value).decode("ascii")
        except UnicodeError:
            raise SessionStorageError("Could not read the saved Rahvan sign-in.") from None
        finally:
            api.SecKeychainItemFreeContent(None, value)

    def write(self, token):
        api, core = self._api()
        value = token.encode("ascii")
        status = api.SecKeychainAddGenericPassword(None, *self.identity, len(value), value, None)
        if status != -25299:  # errSecDuplicateItem
            self._check(status)
            return
        item = c.c_void_p()
        self._check(api.SecKeychainFindGenericPassword(None, *self.identity, None, None, c.byref(item)))
        try:
            self._check(api.SecKeychainItemModifyAttributesAndData(item, None, len(value), value))
        finally:
            core.CFRelease(item)

    def clear(self):
        api, core = self._api()
        item = c.c_void_p()
        status = api.SecKeychainFindGenericPassword(None, *self.identity, None, None, c.byref(item))
        if status == -25300:
            return
        self._check(status)
        try:
            self._check(api.SecKeychainItemDelete(item))
        finally:
            core.CFRelease(item)
