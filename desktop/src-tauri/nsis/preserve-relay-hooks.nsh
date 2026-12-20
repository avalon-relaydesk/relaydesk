; Avalon ADR-05 NSIS Uninstaller Guard Reference Template
; ============================================================================
; Purpose:
;   Protect `%LOCALAPPDATA%\Avalon\.relay` (local ledger, pairing keys,
;   tokens, sync.sqlite, desktop-prefs.json) during NSIS upgrades and
;   uninstalls.
;
; Status:
;   Reference template (NOT auto-wired in tauri.conf.json yet to keep the
;   cloud windows-release.yml NSIS build 100% deterministic without local
;   makensis verification). Enable via `bundle.windows.nsis.installerHooks`
;   in `tauri.windows.conf.json` once validated on a Windows CI runner.
;
; Behavior:
;   1. Standard Tauri v2 NSIS `uninstall.exe` already uses non-recursive
;      `RMDir "$INSTDIR"`, so `$INSTDIR\.relay` is preserved on upgrades
;      and standard uninstalls.
;   2. These hooks add explicit operator visibility and prevent silent
;      data deletion or ambiguous leftover state during interactive uninstall.

!macro NSIS_HOOK_PREUNINSTALL
  ; Never touch `$INSTDIR\.relay` during silent upgrade (`/S`) or normal uninstall.
  IfSilent avalon_adr05_pre_done
  IfFileExists "$INSTDIR\.relay\*.*" 0 avalon_adr05_pre_done
    DetailPrint "Avalon ADR-05: preserving local user state under $INSTDIR\.relay"
  avalon_adr05_pre_done:
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ; Inform interactive users that `.relay` was intentionally preserved so
  ; reinstalls keep ledgers/keys intact, or can be removed manually if desired.
  IfSilent avalon_adr05_post_done
  IfFileExists "$INSTDIR\.relay\*.*" 0 avalon_adr05_post_done
    DetailPrint "Avalon ADR-05: user ledger and tokens preserved at $INSTDIR\.relay (delete manually to purge)."
  avalon_adr05_post_done:
!macroend
