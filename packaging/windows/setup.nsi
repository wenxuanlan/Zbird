Unicode true
!include "MUI2.nsh"
!include "x64.nsh"
!include "FileFunc.nsh"
!define UninstallKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\Zbird-2.7"
Name "竹鸟 Zbird 2.7.3"
OutFile "Zbird-2.7.3-Windows-x64-Setup.exe"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\Zbird-2.7"
SetCompressor /SOLID lzma
SetCompressorDictSize 32
Icon "payload\icon.ico"
UninstallIcon "payload\icon.ico"
VIProductVersion "2.7.3.0"
VIAddVersionKey "ProductName" "竹鸟 Zbird"
VIAddVersionKey "FileDescription" "竹鸟 Zbird 2.7.3 安装程序"
VIAddVersionKey "FileVersion" "2.7.3"
VIAddVersionKey "ProductVersion" "2.7.3"
VIAddVersionKey "LegalCopyright" "Zbird contributors • MITNC-1.0"
!define MUI_ICON "payload\icon.ico"
!define MUI_UNICON "payload\icon.ico"
!define MUI_WELCOMEPAGE_TITLE "安装竹鸟 2.7.3"
!define MUI_WELCOMEPAGE_TEXT "将为当前用户安装桌面端和内置 Python 服务，不需要管理员权限。$\r$\n$\r$\n升级前请退出竹鸟 2.7 并备份用户目录。启用向量记忆后，历史内容和查询可能外发并计费；如不希望外发，请先在旧版关闭该功能。$\r$\n$\r$\n模型和 QQ 网关不随软件提供。首次使用请在设置中配置模型。"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "payload\LICENSE"
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\desktop\Zbird.exe"
!define MUI_FINISHPAGE_RUN_TEXT "启动竹鸟"
!insertmacro MUI_PAGE_FINISH
!define MUI_UNCONFIRMPAGE_TEXT_TOP "将卸载竹鸟 2.7。设置、聊天记录和工作区保留在 %APPDATA%\Zbird\2.7。请先从托盘退出软件。"
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Var Verify
Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_OK|MB_ICONSTOP "本安装包仅支持 Windows x64。" /SD IDOK
    Abort
  ${EndIf}
FunctionEnd

!macro CheckClosed
  IfFileExists "$INSTDIR\desktop\Zbird.exe" 0 not_running
  ClearErrors
  FileOpen $0 "$INSTDIR\desktop\Zbird.exe" a
  IfErrors busy
  FileClose $0
  Goto not_running
  busy:
    MessageBox MB_OK|MB_ICONSTOP "请先从托盘退出竹鸟，然后重试。" /SD IDOK
    SetErrorLevel 2
    Abort
  not_running:
!macroend

Section "竹鸟" Main
  SetShellVarContext current
  StrCpy $INSTDIR "$LOCALAPPDATA\Programs\Zbird-2.7"
  ${GetParameters} $0
  ClearErrors
  ${GetOptions} $0 "/VERIFYONLY" $1
  IfErrors normal
  IfSilent 0 normal
    StrCpy $Verify "yes"
    StrCpy $INSTDIR "$TEMP\Zbird-verify-2.7"
    IfFileExists "$INSTDIR\*.*" refused install
  normal:
    IfFileExists "$INSTDIR\*.*" 0 install
    IfFileExists "$INSTDIR\manifest.sha256" install refused
  refused:
    MessageBox MB_OK|MB_ICONSTOP "安装目录已存在且不属于本版本，未覆盖。" /SD IDOK
    SetErrorLevel 2
    Abort
  install:
  !insertmacro CheckClosed
  SetOutPath "$INSTDIR"
  SetOverwrite on
  File /r "payload\*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  StrCmp $Verify "yes" done
  CreateShortcut "$DESKTOP\竹鸟 2.7.lnk" "$INSTDIR\desktop\Zbird.exe" "" "$INSTDIR\icon.ico"
  CreateShortcut "$SMPROGRAMS\竹鸟 2.7.lnk" "$INSTDIR\desktop\Zbird.exe" "" "$INSTDIR\icon.ico"
  WriteRegStr HKCU "${UninstallKey}" "DisplayName" "竹鸟 Zbird 2.7.3"
  WriteRegStr HKCU "${UninstallKey}" "DisplayVersion" "2.7.3"
  WriteRegStr HKCU "${UninstallKey}" "DisplayIcon" "$INSTDIR\icon.ico"
  WriteRegStr HKCU "${UninstallKey}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UninstallKey}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKCU "${UninstallKey}" "NoModify" 1
  WriteRegDWORD HKCU "${UninstallKey}" "NoRepair" 1
  done:
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  StrCmp $INSTDIR "$LOCALAPPDATA\Programs\Zbird-2.7" allowed
  StrCmp $INSTDIR "$TEMP\Zbird-verify-2.7" 0 refused
  StrCpy $Verify "yes"
  Goto allowed
  refused:
    SetErrorLevel 2
    Abort
  allowed:
  IfFileExists "$INSTDIR\manifest.sha256" 0 refused
  !insertmacro CheckClosed
  StrCmp $Verify "yes" skip_os
  Delete "$DESKTOP\竹鸟 2.7.lnk"
  Delete "$SMPROGRAMS\竹鸟 2.7.lnk"
  DeleteRegKey HKCU "${UninstallKey}"
  skip_os:
  !include "uninstall.nsh"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
