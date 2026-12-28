"""Windows device state on local NTFS. Loaded only on a native NT host."""
from contextlib import contextmanager
import msvcrt
import os
import stat

import pywintypes
import win32api
import win32con
import win32file
import win32security as security

from client.device_state import busy, unsafe


class WindowsState:
    lock_name = ".pairing.lock"

    def __init__(self):
        try:
            token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
            try:
                self.owner = security.GetTokenInformation(token, security.TokenUser)[0]
            finally:
                token.Close()
            sid = security.ConvertSidToStringSid(self.owner)
            self.attributes = pywintypes.SECURITY_ATTRIBUTES()
            self.attributes.bInheritHandle = False
            self.attributes.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                f"O:{sid}D:P(A;OICI;FA;;;{sid})", 1)
        except pywintypes.error:
            raise unsafe() from None

    def check_path(self, path):
        # Reject UNC/device paths, ADS, non-persistent ACLs and junction traversal.
        if (len(path.drive) != 2 or path.drive[1] != ":" or not path.is_absolute()
                or ".." in path.parts or path.is_reserved()
                or any(":" in part or part.endswith((" ", ".")) for part in path.parts[1:])):
            raise unsafe()
        try:
            if (win32file.GetDriveType(path.anchor) != 3
                    or win32api.GetVolumeInformation(path.anchor)[4] != "NTFS"):
                raise unsafe()
        except pywintypes.error:
            raise unsafe() from None
        for parent in reversed(path.parents):
            if parent.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise unsafe()

    def mkdir(self, path):
        # The parent must already exist. The private DACL applies at creation,
        # including to SQLite-created journals and replacement files.
        try:
            win32file.CreateDirectory(str(path), self.attributes)
        except pywintypes.error as exc:
            if exc.winerror != 183:  # ERROR_ALREADY_EXISTS
                raise unsafe() from None

    def create_file(self, path):
        # A Windows token's default owner can be a group. Inheriting the parent
        # DACL alone does not set the owner to the current user.
        self.check_path(path)
        try:
            handle = win32file.CreateFile(
                str(path), win32con.GENERIC_READ | win32con.GENERIC_WRITE, win32con.FILE_SHARE_READ,
                self.attributes, win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None)
        except pywintypes.error:
            raise unsafe() from None
        try:
            fd = msvcrt.open_osfhandle(int(handle), os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            handle.Close()
            raise
        handle.Detach()  # The CRT descriptor now owns the handle.
        return fd

    def verify(self, path, info, directory):
        self.check_path(path)
        try:
            sd = security.GetFileSecurity(str(path), security.OWNER_SECURITY_INFORMATION |
                                          security.DACL_SECURITY_INFORMATION)
            acl = sd.GetSecurityDescriptorDacl()
            if sd.GetSecurityDescriptorOwner() != self.owner or acl is None:
                raise unsafe()
            if directory and not sd.GetSecurityDescriptorControl()[0] & 0x1000:  # SE_DACL_PROTECTED
                raise unsafe()
            granted = False
            for index in range(acl.GetAceCount()):
                ace = acl.GetAce(index)
                # Reject object, callback, deny and unknown ACE types. An empty
                # or inherit-only grant cannot establish private access.
                kind, flags = ace[0]
                if kind != security.ACCESS_ALLOWED_ACE_TYPE or ace[2] != self.owner:
                    raise unsafe()
                if not flags & 0x08 and (not directory or flags & 0x07 == 0x03):
                    granted = True  # OI + CI, no NO_PROPAGATE
            if not granted:
                raise unsafe()
        except pywintypes.error:
            raise unsafe() from None

    @contextmanager
    def lock(self, root):
        # CREATE_NEW serializes contenders. Kernel close on process death also
        # removes the lock. Never open, truncate or delete someone else's file.
        try:
            handle = win32file.CreateFile(
                str(root / self.lock_name), win32con.GENERIC_WRITE | win32con.DELETE, 0,
                self.attributes, win32con.CREATE_NEW, win32con.FILE_FLAG_DELETE_ON_CLOSE, None)
        except pywintypes.error as exc:
            if exc.winerror in (32, 80, 183) or (
                    exc.winerror == 5 and any(p.name == self.lock_name for p in root.iterdir())):
                raise busy() from None
            raise unsafe() from None
        try:
            yield
        finally:
            handle.Close()
