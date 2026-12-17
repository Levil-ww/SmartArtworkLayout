Unicode true
RequestExecutionLevel user
Name "图稿自动智能排版 1.0.7"
OutFile "..\..\outputs\程序版本\01-最新版本\安装版-v1.0.7-20261217\图稿自动智能排版-1.0.7-Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\AutoLayoutTool\1.0.7"
VIProductVersion 1.0.7.0
VIAddVersionKey "FileDescription" "图稿自动智能排版安装程序"
VIAddVersionKey "FileVersion" "1.0.7"
VIAddVersionKey "ProductName" "图稿自动智能排版"
SetCompressor zlib
!include MUI2.nsh
!define MUI_ICON "..\..\src\assets\icons\SmartPrintLayout.ico"
!define APP "图稿自动智能排版 1.0.7"
!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\AutoLayout107"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\AutoLayoutTool.exe"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"
Section
SetOutPath "$INSTDIR"
File /r "runtime\AutoLayoutTool\*"
WriteUninstaller "$INSTDIR\Uninstall.exe"
CreateShortcut "$DESKTOP\${APP}.lnk" "$INSTDIR\AutoLayoutTool.exe"
CreateShortcut "$SMPROGRAMS\${APP}.lnk" "$INSTDIR\AutoLayoutTool.exe"
WriteRegStr HKCU "${KEY}" "DisplayName" "${APP}"
WriteRegStr HKCU "${KEY}" "DisplayVersion" "1.0.7"
WriteRegStr HKCU "${KEY}" "DisplayIcon" "$INSTDIR\AutoLayoutTool.exe"
WriteRegStr HKCU "${KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
SectionEnd
Section Uninstall
!include files.nsh
Delete "$DESKTOP\${APP}.lnk"
Delete "$SMPROGRAMS\${APP}.lnk"
DeleteRegKey HKCU "${KEY}"
Delete "$INSTDIR\Uninstall.exe"
RMDir "$INSTDIR"
SectionEnd
