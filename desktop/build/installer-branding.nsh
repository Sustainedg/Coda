; 安装向导的自定义入口 —— 由 electron-builder 的 nsis.include 引入。
;
; 做三件事：
;   1. 补一页品牌欢迎页（默认向导没有 welcome page）；
;   2. 固定「仅当前用户」安装；
;   3. 在「选择安装位置」之后插一页「数据目录」，让 C 盘空间不足的用户
;      在安装时就能把数据放到其他磁盘（写 userData/desktop-settings.json）。
;   （后端直跑只读 app-backend、字节码预编译已前移到构建期，安装收尾不再需要预热。）
;
; 为什么数据目录页只在首次安装出现：
;   - 自动更新（`--updated`）/ 静默安装（`/S`）不打扰用户；
;   - 已有 desktop-settings.json（之前装过、或在应用设置里改过）直接跳过，
;     避免重装时把用户的数据路径改回默认；
;   - 安装完成后仍可在「设置 → 桌面 → 数据目录」里修改。
;
; 注意：本文件由 electron-builder 放在主脚本**之前** include，所以标准 include
; 需要在这里自己带上；MUI2 自带 include guard，后文再 include 不会重复定义。
;
; 注意：本文件只在 oneClick=false（向导模式）时生效；one-click 安装器不会走这里。

!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "nsDialogs.nsh"
!include "MUI2.nsh"

; electron-builder 会传 APP_FILENAME（安装目录名 / Electron userData 目录名，
; 本项目是 Coda）。单独用 makensis 调试时没有这个定义，兜底成 Coda。
!ifndef APP_FILENAME
  !define APP_FILENAME "Coda"
!endif

!macro customWelcomePage
  !insertmacro skipPageIfUpdated
  !insertmacro MUI_PAGE_WELCOME
!macroend

; 固定「仅当前用户」安装。
; 由 multiUserUi.nsh 在「安装范围」页的 PRE 里插入：把 $isForceCurrentInstall 置 1 后，
; 该页会设置 per-user 模式并 Abort（整页跳过）。这样不会出现「选所有用户 → UAC 二次启动
; → 安装器窗口重开、重看欢迎/许可页」的流程；安装目录留在当前用户可写的位置，
; electron-updater 的静默更新也才成立（见 electron-builder.yml 的 nsis 注释）。
!macro customInstallMode
  StrCpy $isForceCurrentInstall "1"
!macroend

; 数据目录页只属于安装器：卸载器编译时不要带上它。
!ifndef BUILD_UNINSTALLER

; 安装向导里用户选择的数据目录（空 = 使用默认 userData\data）。
Var CodaDataDir
Var CodaDataDirField
Var CodaDataDirBrowseButton

; electron-builder 在 MUI_PAGE_DIRECTORY 之后、MUI_PAGE_INSTFILES 之前插入这个宏。
!macro customPageAfterChangeDir
  Page custom CodaDataDirPageCreate CodaDataDirPageLeave
!macroend

Function CodaDataDirPageCreate
  ; 自动更新 / 静默安装：跳过。
  ;
  ; 这里不用 ${isUpdated}：它展开后要调 StdUtils 插件，而 electron-builder 的
  ; `!addplugindir` 在自定义 include 之后才出现，函数在 include 时就会报
  ; 「Plugin not found」。updater 固定把 --updated 放在第一个参数
  ; （见 electron-updater 的 NsisUpdater.doInstall），直接查参数即可。
  ${GetParameters} $R8
  StrCpy $R9 $R8 9
  StrCmp $R9 "--updated" 0 +2
    Abort
  ${If} ${Silent}
    Abort
  ${EndIf}
  ; 已存在配置：保留用户原来的选择，不再打扰。
  IfFileExists "$APPDATA\${APP_FILENAME}\desktop-settings.json" 0 +2
    Abort

  !insertmacro MUI_HEADER_TEXT "数据目录" "选择 Coda 的数据存放位置，留空使用默认位置。"

  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}

  ${NSD_CreateLabel} 0u 0u 100% 24u "对话数据库、工作区、附件和内核配置都会存放在这里。C 盘空间不足时，建议选择其他磁盘上的文件夹。"
  Pop $1
  ${NSD_CreateLabel} 0u 30u 100% 10u "数据目录（留空使用默认：$APPDATA\${APP_FILENAME}\data）"
  Pop $1
  ${NSD_CreateDirRequest} 0u 42u 75% 12u "$CodaDataDir"
  Pop $CodaDataDirField
  ${NSD_CreateBrowseButton} 77% 42u 23% 12u "浏览..."
  Pop $CodaDataDirBrowseButton
  ${NSD_OnClick} $CodaDataDirBrowseButton CodaDataDirBrowse
  ${NSD_CreateLabel} 0u 60u 100% 10u "目标文件夹必须可写；安装完成后也可以在「设置 → 桌面 → 数据目录」里修改。"
  Pop $1

  nsDialogs::Show
FunctionEnd

Function CodaDataDirBrowse
  ${NSD_GetText} $CodaDataDirField $CodaDataDir
  nsDialogs::SelectFolderDialog "选择 Coda 数据目录" "$CodaDataDir"
  Pop $0
  ${If} $0 != "error"
  ${AndIf} $0 != ""
    ${NSD_SetText} $CodaDataDirField "$0"
  ${EndIf}
FunctionEnd

Function CodaDataDirPageLeave
  ${NSD_GetText} $CodaDataDirField $CodaDataDir
  ${If} $CodaDataDir == ""
    Return
  ${EndIf}
  GetFullPathName $R9 "$CodaDataDir"
  StrCpy $CodaDataDir "$R9"
  CreateDirectory "$CodaDataDir"
  ClearErrors
  FileOpen $R0 "$CodaDataDir\.coda-write-probe" w
  ${If} ${Errors}
    MessageBox MB_ICONEXCLAMATION|MB_OK "无法写入该目录：$\r$\n$CodaDataDir$\r$\n请换一个位置，或检查权限。"
    Abort
  ${EndIf}
  FileClose $R0
  Delete "$CodaDataDir\.coda-write-probe"
FunctionEnd

; 安装文件全部落盘后执行：把用户的选择写进 userData/desktop-settings.json。
; 空值（更新 / 静默 / 用户留空）不写，应用继续用默认目录。
!macro customInstall
  ${If} $CodaDataDir != ""
    ; Windows 反斜杠换成 JSON 友好的正斜杠；应用侧 path.resolve 会归一成平台路径。
    StrCpy $R1 "$CodaDataDir"
    StrCpy $R2 ""
    ${Do}
      StrCpy $R3 "$R1" 1
      ${If} $R3 == ""
        ${ExitDo}
      ${EndIf}
      ${If} $R3 == "\"
        StrCpy $R3 "/"
      ${EndIf}
      StrCpy $R2 "$R2$R3"
      StrCpy $R1 "$R1" "" 1
    ${Loop}
    StrCpy $R4 '{"dataDir": "$R2"}'
    CreateDirectory "$APPDATA\${APP_FILENAME}"
    ClearErrors
    FileOpen $R0 "$APPDATA\${APP_FILENAME}\desktop-settings.json" w
    ${If} ${Errors}
      MessageBox MB_ICONEXCLAMATION|MB_OK "无法写入数据目录配置：$APPDATA\${APP_FILENAME}\desktop-settings.json$\r$\n应用将使用默认数据目录。"
    ${Else}
      ; UTF-16LE + BOM：中文用户名 / 中文目录在安装器里最稳；应用读取时兼容 UTF-8 与 UTF-16LE。
      FileWriteUTF16LE /BOM $R0 "$R4"
      FileClose $R0
    ${EndIf}
  ${EndIf}

!macroend

!endif
