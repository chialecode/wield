; WIELD Thin-Core Per-User Windows Installer (NSIS 3.13)
; Enforces all WIELD packaging contracts (docs/dev-rules/engineering.md section 4.1, DEC-024):
; - Pinned NSIS v3.13 (`makensis -WX`, zero warnings)
; - RequestExecutionLevel user (per-user, no UAC), SetCompressor /SOLID lzma
; - Strict lowercase channels: wield / wield-dev / wield-dev-test
; - ALL-CAPS display names: WIELD / WIELD Dev / WIELD Dev Test
; - CLI flags: /S, /D=<dir> (unquoted last arg), /RELAUNCH, /NODESKTOP, /UPDATE
; - Foreign Uninstall.exe rejection -> exit code 7
; - Running instance graceful quit via `--quit-for-update` + 30s mutex & exe write-unlock wait
;   (NEVER force-kills!) -> exit codes 3 (busy), 4 (timeout/locked), 5 (cannot request quit)
; - Over-install runs prior `Uninstall.exe /S /UPDATE _?=$INSTDIR` first; checks `IfErrors`
;   after writing new files -> exit code 8 WITHOUT overwriting prior Uninstall.exe or registry
; - Start Menu shortcut created ONLY on first install, /D= relocation, or interactive install;
;   silent over-install NEVER creates, overwrites, or deletes the Start Menu shortcut
; - Full uninstall preserves unified app data (%LOCALAPPDATA%\<channel>),
;   user documents (<Documents>\<channel>), and <WIELD_MODELS_DIR>

Unicode true

!if "${NSIS_VERSION}" != "v3.13"
  !error "NSIS v3.13 is required to compile WIELD installer (got ${NSIS_VERSION})"
!endif

!ifndef WIELD_CHANNEL
  !error "WIELD_CHANNEL must be defined (wield | wield-dev | wield-dev-test)"
!endif
!ifndef WIELD_DISPLAY_NAME
  !error "WIELD_DISPLAY_NAME must be defined"
!endif
!ifndef WIELD_VERSION
  !error "WIELD_VERSION must be defined"
!endif
!ifndef WIELD_VI_VERSION
  !error "WIELD_VI_VERSION must be defined (four-part numeric version A.B.C.D)"
!endif
!ifndef WIELD_ICON_FILE
  !error "WIELD_ICON_FILE must be defined"
!endif
!ifndef WIELD_STAGING_DIR
  !error "WIELD_STAGING_DIR must be defined"
!endif
!ifndef WIELD_LICENSE_FILE
  !error "WIELD_LICENSE_FILE must be defined"
!endif
!ifndef WIELD_OUT_FILE
  !error "WIELD_OUT_FILE must be defined"
!endif
!ifndef WIELD_REGISTER_PROTOCOL
  !define WIELD_REGISTER_PROTOCOL "0"
!endif
!ifndef WIELD_CREATE_DESKTOP_ON_UPDATE
  !define WIELD_CREATE_DESKTOP_ON_UPDATE "0"
!endif
!ifndef WIELD_ESTIMATED_KB
  !define WIELD_ESTIMATED_KB "185000"
!endif

!define WIELD_UNINSTALL_ID "app.desktop.${WIELD_CHANNEL}"
!define WIELD_UNINSTALL_REGKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${WIELD_UNINSTALL_ID}"
!define WIELD_AUTOSTART_REGKEY "Software\Microsoft\Windows\CurrentVersion\Run"
!define WIELD_EXE_NAME "${WIELD_CHANNEL}.exe"
!define WIELD_MUTEX_NAME "Local\WieldSingleInstance-${WIELD_CHANNEL}"
!define WIELD_CHANNEL_MARKER ".wield-channel"

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"
!include "StrFunc.nsh"

${StrLoc}

Name "${WIELD_DISPLAY_NAME} ${WIELD_VERSION}"
OutFile "${WIELD_OUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\${WIELD_CHANNEL}"
InstallDirRegKey HKCU "${WIELD_UNINSTALL_REGKEY}" "InstallLocation"
RequestExecutionLevel user
ManifestDPIAware true
ManifestDPIAwareness PerMonitorV2
SetCompressor /SOLID lzma
ShowInstDetails show
ShowUnInstDetails show

VIProductVersion "${WIELD_VI_VERSION}"
VIFileVersion "${WIELD_VI_VERSION}"
VIAddVersionKey /LANG=1033 "ProductName" "${WIELD_DISPLAY_NAME}"
VIAddVersionKey /LANG=1033 "CompanyName" "WIELD"
VIAddVersionKey /LANG=1033 "FileDescription" "${WIELD_DISPLAY_NAME} Setup"
VIAddVersionKey /LANG=1033 "FileVersion" "${WIELD_VERSION}"
VIAddVersionKey /LANG=1033 "ProductVersion" "${WIELD_VERSION}"
VIAddVersionKey /LANG=1033 "LegalCopyright" "Copyright (c) 2026 WIELD (MIT)"

!define MUI_ICON "${WIELD_ICON_FILE}"
!define MUI_UNICON "${WIELD_ICON_FILE}"
!define MUI_ABORTWARNING

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "${WIELD_LICENSE_FILE}"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

; Installer runtime state variables
Var PrevInstallDir
Var IsUpdate
Var IsRelocation
Var FlagRelaunch
Var FlagNoDesktop

; Uninstaller runtime state variable
Var UnFlagUpdate

; ---------------------------------------------------------------------------
; Shared helpers (installer + uninstaller)
; ---------------------------------------------------------------------------

!macro DEFINE_COMMON_HELPERS UN
; Strip trailing backslash from string on stack (returns trimmed string on stack).
Function ${UN}TrimTrailingSlash
  Exch $0
  Push $1
  Push $2
  ${Do}
    StrLen $1 $0
    ${If} $1 <= 3
      ${ExitDo}
    ${EndIf}
    IntOp $1 $1 - 1
    StrCpy $2 $0 1 $1
    ${If} $2 == "\"
      StrCpy $0 $0 $1
    ${Else}
      ${ExitDo}
    ${EndIf}
  ${Loop}
  Pop $2
  Pop $1
  Exch $0
FunctionEnd

; Check whether the channel single-instance mutex exists. Returns "1" or "0" on stack.
Function ${UN}IsMutexHeld
  Push $0
  System::Call 'kernel32::OpenMutexW(i 0x00100000, i 0, w "${WIELD_MUTEX_NAME}") p .r0'
  ${If} $0 != 0
    System::Call 'kernel32::CloseHandle(p r0)'
    StrCpy $0 "1"
  ${Else}
    StrCpy $0 "0"
  ${EndIf}
  Exch $0
FunctionEnd

; Check whether a file path (on stack) does not exist OR can be opened exclusively for write.
; Returns "1" (unlocked/absent) or "0" (locked) on stack.
Function ${UN}IsFileWriteUnlocked
  Exch $0
  Push $1
  IfFileExists "$0" 0 absent_ok
  ; CreateFileW(path, GENERIC_WRITE=0x40000000, dwShareMode=0, NULL, OPEN_EXISTING=3, 0, NULL)
  System::Call 'kernel32::CreateFileW(w r0, i 0x40000000, i 0, p 0, i 3, i 0, p 0) p .r1'
  ${If} $1 != -1
    System::Call 'kernel32::CloseHandle(p r1)'
    StrCpy $0 "1"
  ${Else}
    StrCpy $0 "0"
  ${EndIf}
  Goto check_done
absent_ok:
  StrCpy $0 "1"
check_done:
  Pop $1
  Exch $0
FunctionEnd

; Gracefully request running channel instance (under dir on stack) to quit and wait up to 30s
; for BOTH single-instance mutex release AND executable write-unlock (launcher + pythonw.exe).
; Returns exit code on stack: 0=ready, 3=busy, 4=timeout/locked, 5=cannot request quit.
Function ${UN}EnsureRunningInstanceStopped
  Exch $0 ; target install dir
  Push $1 ; launcher exe path
  Push $2 ; pythonw exe path
  Push $3 ; scratch / exit code
  Push $4 ; retry counter
  Push $5 ; check status

  StrCpy $1 "$0\${WIELD_EXE_NAME}"
  StrCpy $2 "$0\app\.venv\Scripts\pythonw.exe"

  Call ${UN}IsMutexHeld
  Pop $3
  ${If} $3 == "1"
    IfFileExists "$1" 0 cannot_request
    ClearErrors
    ExecWait '"$1" --quit-for-update' $3
    IfErrors cannot_request
    ${If} $3 == 3
      StrCpy $0 "3"
      Goto stop_done
    ${EndIf}
    ${If} $3 == 5
      StrCpy $0 "5"
      Goto stop_done
    ${EndIf}
    ${If} $3 != 0
      StrCpy $0 "5"
      Goto stop_done
    ${EndIf}
  ${EndIf}

  ; Wait up to 30 seconds (150 x 200ms) for mutex release AND write-unlock on both binaries.
  StrCpy $4 0
  ${Do}
    Call ${UN}IsMutexHeld
    Pop $5
    ${If} $5 == "0"
      Push $1
      Call ${UN}IsFileWriteUnlocked
      Pop $5
      ${If} $5 == "1"
        Push $2
        Call ${UN}IsFileWriteUnlocked
        Pop $5
        ${If} $5 == "1"
          StrCpy $0 "0"
          Goto stop_done
        ${EndIf}
      ${EndIf}
    ${EndIf}

    IntOp $4 $4 + 1
    ${If} $4 >= 150
      StrCpy $0 "4"
      Goto stop_done
    ${EndIf}
    Sleep 200
  ${Loop}

cannot_request:
  StrCpy $0 "5"

stop_done:
  Pop $5
  Pop $4
  Pop $3
  Pop $2
  Pop $1
  Exch $0
FunctionEnd
!macroend

!insertmacro DEFINE_COMMON_HELPERS ""
!insertmacro DEFINE_COMMON_HELPERS "un."

; Check whether `$INSTDIR\Uninstall.exe` belongs to a different product or channel.
; Returns "1" if foreign, "0" if safe.
Function IsForeignUninstallPresent
  Push $0
  Push $1
  Push $2
  Push $3

  IfFileExists "$INSTDIR\Uninstall.exe" 0 not_foreign

  ; Safe if $INSTDIR equals our channel's previous registered InstallLocation.
  ${If} $PrevInstallDir != ""
    Push $INSTDIR
    Call TrimTrailingSlash
    Pop $0
    ${If} $0 == $PrevInstallDir
      Goto not_foreign
    ${EndIf}
  ${EndIf}

  ; Safe if our channel marker file exists and matches WIELD_UNINSTALL_ID exactly.
  IfFileExists "$INSTDIR\${WIELD_CHANNEL_MARKER}" 0 is_foreign
  ClearErrors
  FileOpen $1 "$INSTDIR\${WIELD_CHANNEL_MARKER}" r
  IfErrors is_foreign
  FileRead $1 $2
  FileClose $1
  ClearErrors ; FileRead sets the sticky error flag upon reaching EOF
  ; Strip trailing CR/LF
  StrLen $3 $2
  ${DoWhile} $3 > 0
    IntOp $3 $3 - 1
    StrCpy $0 $2 1 $3
    ${If} $0 == "$\r"
    ${OrIf} $0 == "$\n"
      StrCpy $2 $2 $3
    ${Else}
      ${ExitDo}
    ${EndIf}
  ${Loop}
  ${If} $2 == "${WIELD_UNINSTALL_ID}"
    ClearErrors
    Goto not_foreign
  ${EndIf}

is_foreign:
  ClearErrors
  StrCpy $0 "1"
  Goto foreign_done

not_foreign:
  ClearErrors
  StrCpy $0 "0"

foreign_done:
  Pop $3
  Pop $2
  Pop $1
  Exch $0
FunctionEnd

; Atomically write `$INSTDIR\app\.venv\pyvenv.cfg` with `home = $INSTDIR\runtime\python`.
; Sets error flag on failure.
Function WriteAtomicPyvenvCfg
  Push $0
  Push $1
  Push $2
  Push $3
  Push $4
  Push $5
  Push $6

  StrCpy $0 "$INSTDIR\app\.venv\pyvenv.cfg"
  StrCpy $1 "$INSTDIR\runtime\python"
  StrCpy $2 "$INSTDIR\app\.venv\.pyvenv.cfg.install.tmp"
  StrCpy $6 "0"

  ClearErrors
  FileOpen $4 "$2" w
  IfErrors write_err

  IfFileExists "$0" 0 write_fresh
  ClearErrors
  FileOpen $3 "$0" r
  IfErrors write_fresh

  ${Do}
    FileRead $3 $5
    ${If} $5 == ""
      ${ExitDo}
    ${EndIf}
    ; Trim trailing CR/LF
    StrLen $R7 $5
    ${DoWhile} $R7 > 0
      IntOp $R7 $R7 - 1
      StrCpy $R9 $5 1 $R7
      ${If} $R9 == "$\r"
      ${OrIf} $R9 == "$\n"
        StrCpy $5 $5 $R7
      ${Else}
        ${ExitDo}
      ${EndIf}
    ${Loop}

    ${StrLoc} $R9 $5 "home =" ">"
    ${If} $R9 == "0"
      FileWrite $4 "home = $1$\n"
      StrCpy $6 "1"
    ${Else}
      ${StrLoc} $R9 $5 "home=" ">"
      ${If} $R9 == "0"
        FileWrite $4 "home = $1$\n"
        StrCpy $6 "1"
      ${Else}
        ${StrLoc} $R9 $5 "base-prefix" ">"
        ${If} $R9 == "0"
          FileWrite $4 "base-prefix = $1$\n"
        ${Else}
          ${StrLoc} $R9 $5 "base-exec-prefix" ">"
          ${If} $R9 == "0"
            FileWrite $4 "base-exec-prefix = $1$\n"
          ${Else}
            FileWrite $4 "$5$\n"
          ${EndIf}
        ${EndIf}
      ${EndIf}
    ${EndIf}
  ${Loop}
  FileClose $3
  ClearErrors ; FileRead sets the sticky error flag upon reaching EOF

write_fresh:
  ClearErrors
  ${If} $6 == "0"
    FileWrite $4 "home = $1$\n"
  ${EndIf}
  FileClose $4
  IfErrors write_err

  System::Call 'kernel32::MoveFileExW(w "$2", w "$0", i 1) i .r5'
  ${If} $5 == 0
    Delete "$2"
    SetErrors
  ${Else}
    ClearErrors
  ${EndIf}
  Goto cfg_done

write_err:
  SetErrors

cfg_done:
  Pop $6
  Pop $5
  Pop $4
  Pop $3
  Pop $2
  Pop $1
  Pop $0
FunctionEnd

; ---------------------------------------------------------------------------
; Installer initialization
; ---------------------------------------------------------------------------

Function .onInit
  StrCpy $IsUpdate "0"
  StrCpy $IsRelocation "0"
  StrCpy $FlagRelaunch "0"
  StrCpy $FlagNoDesktop "0"
  StrCpy $PrevInstallDir ""

  ; Parse optional flags (/RELAUNCH, /NODESKTOP)
  ${GetParameters} $R0
  ClearErrors
  ${GetOptions} $R0 "/RELAUNCH" $R1
  ${IfNot} ${Errors}
    StrCpy $FlagRelaunch "1"
  ${EndIf}
  ClearErrors
  ${GetOptions} $R0 "/NODESKTOP" $R1
  ${IfNot} ${Errors}
    StrCpy $FlagNoDesktop "1"
  ${EndIf}
  ClearErrors

  ; Detect prior installation of this exact channel
  ReadRegStr $PrevInstallDir HKCU "${WIELD_UNINSTALL_REGKEY}" "InstallLocation"
  ${If} $PrevInstallDir != ""
    Push $PrevInstallDir
    Call TrimTrailingSlash
    Pop $PrevInstallDir
    StrCpy $IsUpdate "1"

    Push $INSTDIR
    Call TrimTrailingSlash
    Pop $R2
    ${If} $R2 != $PrevInstallDir
      StrCpy $IsRelocation "1"
    ${EndIf}
  ${EndIf}
FunctionEnd

; ---------------------------------------------------------------------------
; Main installation section
; ---------------------------------------------------------------------------

Section "Core" SecCore
  ; Normalize $INSTDIR without trailing slash
  Push $INSTDIR
  Call TrimTrailingSlash
  Pop $INSTDIR

  ; Re-evaluate relocation in case user changed directory interactively on MUI directory page
  ${If} $PrevInstallDir != ""
    ${If} $INSTDIR != $PrevInstallDir
      StrCpy $IsRelocation "1"
    ${Else}
      StrCpy $IsRelocation "0"
    ${EndIf}
  ${EndIf}

  ; 1. Reject foreign Uninstall.exe in target directory (exit code 7)
  Call IsForeignUninstallPresent
  Pop $0
  ${If} $0 == "1"
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "Target directory already contains an uninstaller belonging to another application or channel."
    ${EndIf}
    SetErrorLevel 7
    Quit
  ${EndIf}

  ; 2. Gracefully stop running channel instance and verify binary write-unlock (exit codes 3 / 4 / 5)
  ${If} $PrevInstallDir != ""
    Push $PrevInstallDir
  ${Else}
    Push $INSTDIR
  ${EndIf}
  Call EnsureRunningInstanceStopped
  Pop $0
  ${If} $0 != "0"
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "${WIELD_DISPLAY_NAME} is still running or busy (code $0). Please close it and retry."
    ${EndIf}
    SetErrorLevel $0
    Quit
  ${EndIf}

  ; Also verify target $INSTDIR binaries are write-unlocked if relocating onto a directory with files
  ${If} $IsRelocation == "1"
    Push $INSTDIR
    Call EnsureRunningInstanceStopped
    Pop $0
    ${If} $0 != "0"
      SetErrorLevel $0
      Quit
    ${EndIf}
  ${EndIf}

  ; 3. Run previous uninstaller cleanly before writing new files
  ${If} $IsUpdate == "1"
    ${If} $IsRelocation == "1"
      ; Moving install location via /D=: run full uninstall of old copy first
      ${If} ${FileExists} "$PrevInstallDir\Uninstall.exe"
        ExecWait '"$PrevInstallDir\Uninstall.exe" /S _?=$PrevInstallDir' $0
        Delete "$PrevInstallDir\Uninstall.exe"
        RMDir "$PrevInstallDir"
      ${EndIf}
    ${Else}
      ; In-place upgrade: clear prior file manifest while keeping Uninstall.exe, registry, and Start Menu shortcut
      ${If} ${FileExists} "$INSTDIR\Uninstall.exe"
        ExecWait '"$INSTDIR\Uninstall.exe" /S /UPDATE _?=$INSTDIR' $0
      ${EndIf}
    ${EndIf}
  ${EndIf}

  ; 4. Write new payload files and verify zero write errors (exit code 8 on failure, leaving prior Uninstall intact)
  ClearErrors
  SetOverwrite on
  SetOutPath "$INSTDIR"
  File /r "${WIELD_STAGING_DIR}\*.*"
  IfErrors write_failed

  ; Write channel ownership marker
  FileOpen $1 "$INSTDIR\${WIELD_CHANNEL_MARKER}" w
  IfErrors write_failed
  FileWrite $1 "${WIELD_UNINSTALL_ID}$\n"
  FileClose $1
  IfErrors write_failed

  ; Atomically set app\.venv\pyvenv.cfg home = $INSTDIR\runtime\python
  Call WriteAtomicPyvenvCfg
  IfErrors write_failed
  Goto write_ok

write_failed:
  ${IfNot} ${Silent}
    MessageBox MB_OK|MB_ICONSTOP "Failed to write installation files into $INSTDIR (code 8). Close any process locking files and retry."
  ${EndIf}
  SetErrorLevel 8
  Quit

write_ok:
  ; 5. Only after all payload writes succeed, write new Uninstaller and HKCU uninstall entry
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  WriteRegStr HKCU "${WIELD_UNINSTALL_REGKEY}" "DisplayName" "${WIELD_DISPLAY_NAME}"
  WriteRegStr HKCU "${WIELD_UNINSTALL_REGKEY}" "DisplayVersion" "${WIELD_VERSION}"
  WriteRegStr HKCU "${WIELD_UNINSTALL_REGKEY}" "Publisher" "WIELD"
  WriteRegStr HKCU "${WIELD_UNINSTALL_REGKEY}" "DisplayIcon" "$INSTDIR\${WIELD_EXE_NAME},0"
  WriteRegStr HKCU "${WIELD_UNINSTALL_REGKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${WIELD_UNINSTALL_REGKEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${WIELD_UNINSTALL_REGKEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${WIELD_UNINSTALL_REGKEY}" "NoModify" 1
  WriteRegDWORD HKCU "${WIELD_UNINSTALL_REGKEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${WIELD_UNINSTALL_REGKEY}" "EstimatedSize" ${WIELD_ESTIMATED_KB}

  ; 6. Start Menu shortcut discipline:
  ;    Create ONLY on first install, /D= relocation, or interactive (non-silent) install.
  ;    Silent over-install NEVER creates, overwrites, or deletes the Start Menu shortcut
  ;    (preserving any prior mixed-case or user-customized Start Menu shortcut intact).
  ${If} $IsUpdate == "0"
  ${OrIf} $IsRelocation == "1"
    Delete "$SMPROGRAMS\${WIELD_DISPLAY_NAME}.lnk"
    CreateShortcut "$SMPROGRAMS\${WIELD_DISPLAY_NAME}.lnk" "$INSTDIR\${WIELD_EXE_NAME}" "" "$INSTDIR\${WIELD_EXE_NAME}" 0
  ${Else}
    ${IfNot} ${Silent}
      Delete "$SMPROGRAMS\${WIELD_DISPLAY_NAME}.lnk"
      CreateShortcut "$SMPROGRAMS\${WIELD_DISPLAY_NAME}.lnk" "$INSTDIR\${WIELD_EXE_NAME}" "" "$INSTDIR\${WIELD_EXE_NAME}" 0
    ${EndIf}
  ${EndIf}

  ; 7. Desktop shortcut (skipped when /NODESKTOP is passed; created on first install, relocation, or dev updates).
  ;    Delete first so NTFS updates any prior mixed-case filename to exact ALL-CAPS ${WIELD_DISPLAY_NAME}.lnk.
  ${If} $FlagNoDesktop != "1"
    ${If} $IsUpdate == "0"
    ${OrIf} $IsRelocation == "1"
    ${OrIf} "${WIELD_CREATE_DESKTOP_ON_UPDATE}" == "1"
      Delete "$DESKTOP\${WIELD_DISPLAY_NAME}.lnk"
      CreateShortcut "$DESKTOP\${WIELD_DISPLAY_NAME}.lnk" "$INSTDIR\${WIELD_EXE_NAME}" "" "$INSTDIR\${WIELD_EXE_NAME}" 0
    ${EndIf}
  ${EndIf}

  ; 8. Channel-isolated URI protocol registration (NEVER touches real wield:// on wield-dev-test or release wield)
  !if "${WIELD_REGISTER_PROTOCOL}" == "1"
    WriteRegStr HKCU "Software\Classes\${WIELD_CHANNEL}" "" "URL:${WIELD_DISPLAY_NAME} Protocol"
    WriteRegStr HKCU "Software\Classes\${WIELD_CHANNEL}" "URL Protocol" ""
    WriteRegStr HKCU "Software\Classes\${WIELD_CHANNEL}\DefaultIcon" "" "$INSTDIR\${WIELD_EXE_NAME},0"
    WriteRegStr HKCU "Software\Classes\${WIELD_CHANNEL}\shell\open\command" "" '"$INSTDIR\${WIELD_EXE_NAME}" "%1"'
  !endif

  ; 9. Optional quiet relaunch into tray when /RELAUNCH was supplied
  ${If} $FlagRelaunch == "1"
    Exec '"$INSTDIR\${WIELD_EXE_NAME}" --background'
  ${EndIf}
SectionEnd

; ---------------------------------------------------------------------------
; Uninstaller initialization & section
; ---------------------------------------------------------------------------

Function un.onInit
  StrCpy $UnFlagUpdate "0"
  ${GetParameters} $R0
  ClearErrors
  ${GetOptions} $R0 "/UPDATE" $R1
  ${IfNot} ${Errors}
    StrCpy $UnFlagUpdate "1"
  ${EndIf}
  ClearErrors
FunctionEnd

Section "Uninstall"
  Push $INSTDIR
  Call un.TrimTrailingSlash
  Pop $INSTDIR

  ; On full uninstall, gracefully ask running instance to quit first (never force-kill)
  ${If} $UnFlagUpdate != "1"
    Push $INSTDIR
    Call un.EnsureRunningInstanceStopped
    Pop $0
    ${If} $0 != "0"
      ${IfNot} ${Silent}
        MessageBox MB_OK|MB_ICONSTOP "${WIELD_DISPLAY_NAME} is still running or busy (code $0). Please close it and retry."
      ${EndIf}
      SetErrorLevel $0
      Quit
    ${EndIf}
  ${EndIf}

  ; Remove installed program payload (manifest files & runtime directories)
  Delete "$INSTDIR\${WIELD_EXE_NAME}"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\THIRD-PARTY-NOTICES.txt"
  Delete "$INSTDIR\VERSION.txt"
  Delete "$INSTDIR\build.json"
  Delete "$INSTDIR\${WIELD_CHANNEL_MARKER}"
  RMDir /r "$INSTDIR\assets"
  RMDir /r "$INSTDIR\runtime"
  RMDir /r "$INSTDIR\app"

  ; During /UPDATE, stop here: keep Uninstall.exe, HKCU registry entry, and Start Menu shortcut intact!
  ${If} $UnFlagUpdate == "1"
    Goto uninst_done
  ${EndIf}

  ; Full uninstall: remove shortcuts, autostart value, protocol key, uninstall registry key, and Uninstall.exe
  ; Unified app data (%LOCALAPPDATA%\<channel>), user documents (<Documents>\<channel>),
  ; and <WIELD_MODELS_DIR> are ALWAYS preserved.
  Delete "$SMPROGRAMS\${WIELD_DISPLAY_NAME}.lnk"
  Delete "$DESKTOP\${WIELD_DISPLAY_NAME}.lnk"
  DeleteRegValue HKCU "${WIELD_AUTOSTART_REGKEY}" "${WIELD_UNINSTALL_ID}"
  !if "${WIELD_REGISTER_PROTOCOL}" == "1"
    DeleteRegKey HKCU "Software\Classes\${WIELD_CHANNEL}"
  !endif
  DeleteRegKey HKCU "${WIELD_UNINSTALL_REGKEY}"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"

uninst_done:
SectionEnd
