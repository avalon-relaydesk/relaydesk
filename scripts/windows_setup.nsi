; The packager supplies install.nsh and remove.nsh with matching file lists.
Unicode true
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor /SOLID lzma
SetCompressorDictSize 32
CRCCheck force
Name "Avalon RelayDesk"
OutFile "${BASENAME}-Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\Avalon RelayDesk"
BrandingText "Avalon RelayDesk  ${VERSION}"
ShowInstDetails nevershow
ShowUninstDetails nevershow
VIProductVersion "${VERSION}.0"
VIAddVersionKey ProductName "Avalon RelayDesk"
VIAddVersionKey CompanyName "Avalon RelayDesk"
VIAddVersionKey FileDescription "Avalon RelayDesk • Windows x64"
VIAddVersionKey LegalCopyright "Avalon Contributors"
VIAddVersionKey FileVersion "${VERSION}"
VIAddVersionKey ProductVersion "${VERSION}"
!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"
!define ARP "Software\Microsoft\Windows\CurrentVersion\Uninstall\AvalonRelayDesk"
!define EDGE_CLIENTS "Software\Microsoft\EdgeUpdate\Clients"
!define MUI_ICON "avalon.ico"
!define MUI_UNICON "avalon.ico"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TEXT "$(Welcome)"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TEXT "$(Done)"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"

LangString Welcome ${LANG_ENGLISH} "Install Avalon RelayDesk ${VERSION} for your Windows account. Close Avalon before continuing.$\r$\n$\r$\nThe app includes Python. You'll find it in Start. It will not run automatically at sign-in."
LangString Welcome ${LANG_SIMPCHINESE} "为当前 Windows 用户安装 Avalon RelayDesk ${VERSION}。继续前，请先从托盘退出 Avalon。$\r$\n$\r$\n应用已内置 Python，安装后可从开始菜单打开。默认不开机自启。"
LangString Done ${LANG_ENGLISH} "Open Avalon RelayDesk from Start. Your settings and tasks are stored separately and kept when you uninstall."
LangString Done ${LANG_SIMPCHINESE} "在开始菜单中选择 Avalon RelayDesk 即可打开工作台。设置和任务会单独存放，卸载时保留。"
LangString WrongOS ${LANG_ENGLISH} "Avalon requires 64-bit Windows."
LangString WrongOS ${LANG_SIMPCHINESE} "此安装包需要 64 位 Windows。"
LangString MissingWV ${LANG_ENGLISH} "Install Microsoft's WebView2 Evergreen Runtime and run Setup again. Open Microsoft's download page?"
LangString MissingWV ${LANG_SIMPCHINESE} "需要先安装微软 WebView2 常青版运行时，再重新运行本安装包。打开微软官方下载页吗？"
LangString Occupied ${LANG_ENGLISH} "Setup found an existing installation or other files in $INSTDIR. Exit Avalon and uninstall the earlier version first. Personal data is kept separately."
LangString Occupied ${LANG_SIMPCHINESE} "目标目录 $INSTDIR 已包含程序或其他文件。请先退出并卸载旧版，再检查该目录。个人数据会单独保留。"
LangString Busy ${LANG_ENGLISH} "Quit Avalon from its tray menu before uninstalling."
LangString Busy ${LANG_SIMPCHINESE} "请先在系统托盘菜单中退出 Avalon，再卸载。"
Var Staging

; Look for the installed runtime in both EdgeUpdate client lists.
!macro CheckWebView HIVE
    StrCpy $1 0
    ${Do}
        EnumRegKey $2 ${HIVE} "${EDGE_CLIENTS}" $1
        ${If} $2 == ""
            ${ExitDo}
        ${EndIf}
        IntOp $1 $1 + 1
        ReadRegStr $3 ${HIVE} "${EDGE_CLIENTS}\$2" "name"
        ${If} $3 == "Microsoft Edge WebView2 Runtime"
            ReadRegStr $0 ${HIVE} "${EDGE_CLIENTS}\$2" "pv"
            ${If} $0 != ""
            ${AndIf} $0 != "0.0.0.0"
                ${ExitDo}
            ${EndIf}
        ${EndIf}
    ${Loop}
!macroend

Function .onInit
    SetShellVarContext current
    ${IfNot} ${RunningX64}
        MessageBox MB_ICONSTOP|MB_OK "$(WrongOS)" /SD IDOK
        SetErrorLevel 20
        Abort
    ${EndIf}
    StrCpy $Staging "0"
    ${GetParameters} $0
    ClearErrors
    ${GetOptions} $0 "/STAGE" $1
    ${IfNot} ${Errors}
        ; Isolated test extraction. No shortcuts, registry writes or automatic launch.
        IfSilent +2
        Abort
        IfFileExists "$INSTDIR\.avalon-test-target" +2
        Abort
        StrCpy $Staging "1"
        Return
    ${EndIf}
    StrCpy $INSTDIR "$LOCALAPPDATA\Programs\Avalon RelayDesk"
    SetRegView 32
    StrCpy $0 ""
    !insertmacro CheckWebView HKLM
    ${If} $0 == ""
    ${OrIf} $0 == "0.0.0.0"
        !insertmacro CheckWebView HKCU
    ${EndIf}
    ${If} $0 == ""
    ${OrIf} $0 == "0.0.0.0"
        MessageBox MB_ICONQUESTION|MB_YESNO "$(MissingWV)" /SD IDNO IDNO noWebview
        ExecShell "open" "https://developer.microsoft.com/microsoft-edge/webview2/"
        noWebview:
        SetErrorLevel 21
        Abort
    ${EndIf}
    IfFileExists "$INSTDIR\Avalon.exe" occupied
    IfFileExists "$INSTDIR\Avalon Login.cmd" occupied
    IfFileExists "$INSTDIR\resources\*.*" occupied
    IfFileExists "$INSTDIR\WebView2Loader.dll" occupied
    IfFileExists "$INSTDIR\Uninstall.exe" occupied
    IfFileExists "$INSTDIR\README.txt" occupied
    Return
    occupied:
        MessageBox MB_ICONSTOP|MB_OK "$(Occupied)" /SD IDOK
        SetErrorLevel 22
        Abort
FunctionEnd

Section "Avalon"
    SetOverwrite on
    !include "install.nsh"
    SetOutPath "$INSTDIR"
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    ${If} $Staging == "0"
        CreateShortcut "$SMPROGRAMS\Avalon RelayDesk.lnk" "$INSTDIR\Avalon.exe"
        CreateShortcut "$SMPROGRAMS\Avalon Login.lnk" "$INSTDIR\Avalon Login.cmd" "" "$INSTDIR\Avalon.exe" 0
        SetRegView 64
        WriteRegStr HKCU "${ARP}" "DisplayName" "Avalon RelayDesk"
        WriteRegStr HKCU "${ARP}" "DisplayVersion" "${VERSION}"
        WriteRegStr HKCU "${ARP}" "Publisher" "Avalon RelayDesk"
        WriteRegStr HKCU "${ARP}" "DisplayIcon" "$INSTDIR\Avalon.exe"
        WriteRegStr HKCU "${ARP}" "InstallLocation" "$INSTDIR"
        WriteRegStr HKCU "${ARP}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
        WriteRegStr HKCU "${ARP}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
        WriteRegStr HKCU "${ARP}" "URLInfoAbout" "https://github.com/avalon-relaydesk/relaydesk"
        WriteRegDWORD HKCU "${ARP}" "NoModify" 1
        WriteRegDWORD HKCU "${ARP}" "NoRepair" 1
    ${EndIf}
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    SetRegView 64
    ReadRegStr $0 HKCU "${ARP}" "InstallLocation"
    ${If} $0 != $INSTDIR
        IfFileExists "$INSTDIR\.avalon-test-target" +2
        Abort
    ${EndIf}
    ClearErrors
    Delete "$INSTDIR\Avalon.exe"
    IfErrors 0 +4
        MessageBox MB_ICONSTOP|MB_OK "$(Busy)" /SD IDOK
        SetErrorLevel 23
        Abort
    !include "remove.nsh"
    ReadRegStr $0 HKCU "${ARP}" "InstallLocation"
    ${If} $0 == $INSTDIR
        Delete "$SMPROGRAMS\Avalon RelayDesk.lnk"
        Delete "$SMPROGRAMS\Avalon Login.lnk"
        DeleteRegKey HKCU "${ARP}"
    ${EndIf}
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"
SectionEnd
