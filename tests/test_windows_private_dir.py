"""Private-directory checks, including real NTFS ACLs on Windows PowerShell 5.1."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from desk.pair_client import private_directory


class WindowsPrivateDirectoryErrorTests(unittest.TestCase):
    def test_safe_error_codes_without_echoing_command_or_unexpected_diagnostics(self):
        from desk import windows_acl

        path = Path("unpublished-test-member")
        cases = {
            20: "OWNER", 21: "SHARED", 22: "INHERITED", 23: "REPARSE", 24: "NOT_DIR",
            25: "ACCESS", 26: "CHANGED", 30: "INSPECT", 31: "CREATE", 32: "SET",
            33: "VERIFY", 1: "POWERSHELL",
        }
        for code, kind in cases.items():
            with self.subTest(code=code):
                process = subprocess.CompletedProcess(["private-command"], code,
                                                      stdout=b"private-stdout", stderr=b"private-stderr")
                with patch.object(windows_acl.subprocess, "run", return_value=process) as run:
                    with self.assertRaisesRegex(ValueError, "WINACL_" + kind) as failure:
                        windows_acl.private_directory(path)
                run.assert_called_once()
                for private_text in ("private-command", "private-stdout", "private-stderr",
                                     "GetAccessRules", "SetAccessRuleProtection"):
                    self.assertNotIn(private_text, str(failure.exception))

    def test_surface_only_the_numeric_windows_error_for_acl_write_failure(self):
        from desk import windows_acl

        process = subprocess.CompletedProcess([], 32, stdout=b"0x80070005\r\n", stderr=b"private-details")
        with patch.object(windows_acl.subprocess, "run", return_value=process):
            with self.assertRaisesRegex(ValueError, "WINACL_SET") as failure:
                windows_acl.private_directory(Path("unpublished-test-member"))
        self.assertIn("0x80070005", str(failure.exception))
        self.assertNotIn("private-details", str(failure.exception))

    def test_missing_or_timed_out_powershell_hides_its_command_and_output(self):
        from desk import windows_acl

        errors = [OSError("secret-local-path"), subprocess.TimeoutExpired(["secret-command"], 1)]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with patch.object(windows_acl.subprocess, "run", side_effect=error):
                    with self.assertRaisesRegex(ValueError, "WINACL_POWERSHELL") as failure:
                        windows_acl.private_directory(Path("unpublished-test-member"))
                self.assertTrue(failure.exception.__suppress_context__)
                self.assertNotIn("secret", str(failure.exception))

    def test_powershell_runs_hidden_without_flashing_console_window(self):
        from desk import windows_acl

        ok = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with patch.object(windows_acl.subprocess, "run", return_value=ok) as run, \
             patch.object(windows_acl.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True):
            windows_acl.private_directory(Path("unpublished-test-member"))
        args, kwargs = run.call_args
        self.assertIn("-WindowStyle", args[0])
        self.assertIn("Hidden", args[0])
        self.assertEqual(kwargs.get("creationflags"), 0x08000000)


@unittest.skipUnless(os.name == "nt", "requires Windows NTFS and Windows PowerShell")
class NativeWindowsPrivateDirectoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "member's 凭据"
        self.shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if not self.shell.is_file():
            self.skipTest("Windows PowerShell is not installed")
        drive_format = self.ps("[IO.DriveInfo]::new([IO.Path]::GetPathRoot($target)).DriveFormat")
        if drive_format.stdout.strip() != b"NTFS":
            self.skipTest("TEMP is not on NTFS")

    def ps(self, code, *, path=None, check=True):
        # Tests change only ACLs of disposable directories below the temporary root.
        return subprocess.run(
            [str(self.shell), "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference='Stop'\n$target=$env:RD_TEST_TARGET\n"
             "$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User\n" + code],
            capture_output=True, check=check, timeout=30,
            env={**os.environ, "RD_TEST_TARGET": str(path or self.home)},
        )

    def verify_acl(self, path):
        result = self.ps("""
$acl=Get-Acl -LiteralPath $target
$rules=@($acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
$foreign=@($rules | Where-Object {
    $_.AccessControlType -eq 'Allow' -and $_.IdentityReference.Value -ne $sid.Value
})
$usable=@($rules | Where-Object {
    $_.AccessControlType -eq 'Allow' -and $_.IdentityReference.Value -eq $sid.Value -and
    $_.FileSystemRights -eq 'FullControl' -and
    $_.InheritanceFlags.HasFlag([Security.AccessControl.InheritanceFlags]::ContainerInherit) -and
    $_.InheritanceFlags.HasFlag([Security.AccessControl.InheritanceFlags]::ObjectInherit)
})
@{sameOwner=$acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -eq $sid.Value;
  protected=$acl.AreAccessRulesProtected; foreign=$foreign.Count; usable=$usable.Count} | ConvertTo-Json -Compress
""", path=path)
        acl = json.loads(result.stdout)
        self.assertTrue(acl["sameOwner"])
        self.assertTrue(acl["protected"])
        self.assertEqual(acl["foreign"], 0)
        self.assertGreaterEqual(acl["usable"], 1)

    def test_create_empty_and_reopen_with_existing_credential(self):
        private_directory(self.home)
        self.verify_acl(self.home)
        credential = self.home / "device.json"
        credential.write_bytes(b'{"example":"retained-test-data"}')
        written = credential.stat().st_mtime_ns
        before = self.ps("(Get-Acl -LiteralPath $target).Sddl", path=credential).stdout
        private_directory(self.home)
        self.verify_acl(self.home)
        self.assertEqual(credential.read_bytes(), b'{"example":"retained-test-data"}')
        self.assertEqual(credential.stat().st_mtime_ns, written)
        self.assertEqual(self.ps("(Get-Acl -LiteralPath $target).Sddl", path=credential).stdout, before)

    def test_repair_existing_empty_current_user_directory(self):
        private_directory(self.home)
        self.ps("""
$acl=[IO.Directory]::GetAccessControl($target,[Security.AccessControl.AccessControlSections]::Access)
$acl.SetAccessRuleProtection($false,$true)
[IO.Directory]::SetAccessControl($target,$acl)
""")
        private_directory(self.home)
        self.verify_acl(self.home)

    def test_retry_an_existing_empty_directory_created_by_python(self):
        self.home.mkdir(mode=0o700)
        owned = self.ps("(Get-Acl -LiteralPath $target).GetOwner("
                        "[Security.Principal.SecurityIdentifier]).Value -eq $sid.Value")
        if owned.stdout.strip() == b"True":
            private_directory(self.home)
            self.verify_acl(self.home)
        else:
            # Some elevated shells create a directory owned by BUILTIN\Administrators.
            sddl = "(Get-Acl -LiteralPath $target).Sddl"
            before = self.ps(sddl).stdout
            with self.assertRaisesRegex(ValueError, "WINACL_OWNER"):
                private_directory(self.home)
            self.assertEqual(self.ps(sddl).stdout, before)

    def test_mailbox_reopen_preserves_pending_requests(self):
        from desk.cloud_worker import prepare_mailbox
        prepare_mailbox(self.home, "sample-agent")
        request = self.home / "requests/sample.json"
        request.write_bytes(b'{"example":"retained-mail"}')
        prepare_mailbox(self.home, "sample-agent")
        self.verify_acl(self.home / "requests")
        self.assertEqual(request.read_bytes(), b'{"example":"retained-mail"}')

    def test_refuse_populated_shared_directory_without_changing_files_or_acl(self):
        private_directory(self.home)
        sample = self.home / "device.json"
        sample.write_bytes(b"sample-secret-for-negative-test")
        self.ps("""
$acl=[IO.Directory]::GetAccessControl($target,[Security.AccessControl.AccessControlSections]::Access)
$system=[Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($system,'Read','Allow'))
[IO.Directory]::SetAccessControl($target,$acl)
""")
        sddl = "(Get-Acl -LiteralPath $target).Sddl"
        before = self.ps(sddl).stdout
        with self.assertRaisesRegex(ValueError, "WINACL_SHARED") as failure:
            private_directory(self.home)
        self.assertNotIn("sample-secret-for-negative-test", str(failure.exception))
        self.assertEqual(self.ps(sddl).stdout, before)
        self.assertEqual(sample.read_bytes(), b"sample-secret-for-negative-test")

    def test_refuse_populated_directory_owned_by_another_principal(self):
        private_directory(self.home)
        sample = self.home / "device.json"
        sample.write_bytes(b"existing-test-key")
        changed = self.ps("""
$acl=Get-Acl -LiteralPath $target
$adminGroup=[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$acl.SetOwner($adminGroup)
Set-Acl -LiteralPath $target -AclObject $acl
""", check=False)
        if changed.returncode:
            self.skipTest("current Windows account cannot set a different owner")
        sddl = "(Get-Acl -LiteralPath $target).Sddl"
        before = self.ps(sddl).stdout
        with self.assertRaisesRegex(ValueError, "WINACL_OWNER"):
            private_directory(self.home)
        self.assertEqual(self.ps(sddl).stdout, before)
        self.assertEqual(sample.read_bytes(), b"existing-test-key")

    def test_refuse_inherited_permissions_if_credentials_are_already_present(self):
        private_directory(self.home)
        sample = self.home / "device.json"
        sample.write_bytes(b"synthetic-test-data")
        self.ps("""
$acl=[IO.Directory]::GetAccessControl($target,[Security.AccessControl.AccessControlSections]::Access)
$acl.SetAccessRuleProtection($false,$true)
[IO.Directory]::SetAccessControl($target,$acl)
""")
        before = self.ps("(Get-Acl -LiteralPath $target).Sddl").stdout
        with self.assertRaisesRegex(ValueError, "WINACL_INHERITED"):
            private_directory(self.home)
        self.assertEqual(self.ps("(Get-Acl -LiteralPath $target).Sddl").stdout, before)
        self.assertEqual(sample.read_bytes(), b"synthetic-test-data")

    def test_refuse_directory_junction_without_writing_to_target(self):
        dest = self.root / "outside"
        dest.mkdir()
        made = self.ps("New-Item -ItemType Junction -Path $target -Target "
                       "(Join-Path (Split-Path $target) 'outside') | Out-Null", check=False)
        if made.returncode:
            self.skipTest("current Windows account cannot create the test junction")
        self.addCleanup(os.rmdir, self.home)
        for path in (self.home, self.home / "new-child"):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "WINACL_REPARSE"):
                    private_directory(path)
        self.assertEqual(list(dest.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
