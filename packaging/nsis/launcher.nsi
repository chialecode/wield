; WIELD Thin GUI Launcher (NSIS 3.13)
; Compiles channel launcher: wield.exe / wield-dev.exe / wield-dev-test.exe
; Display names (passed via -DWIELD_DISPLAY_NAME): WIELD / WIELD Dev / WIELD Dev Test
;
; Responsibilities:
; 1. Zero console window flash (GUI subsystem launcher -> pythonw.exe -I -X utf8)
; 2. Embeds channel .ico and Win32 VERSIONINFO matching exact package version
; 3. Atomically self-heals app\.venv\pyvenv.cfg `home` if directory moved
; 4. Injects PYTHONUTF8=1, PYTHONNOUSERSITE=1, WIELD_LAUNCHER_EXE, WIELD_APP_VERSION
;    and clears dirty PYTHONPATH / PYTHONHOME / VIRTUAL_ENV before launch
; 5. Forwards raw arguments and returns exact child exit code via SetErrorLevel

Unicode true

!if "${NSIS_VERSION}" != "v3.13"
  !error "NSIS v3.13 is required to compile WIELD launcher (got ${NSIS_VERSION})"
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
!ifndef WIELD_OUT_FILE
  !error "WIELD_OUT_FILE must be defined"
!endif

!include "FileFunc.nsh"
!include "LogicLib.nsh"
!include "StrFunc.nsh"

${StrLoc}

Name "${WIELD_DISPLAY_NAME}"
OutFile "${WIELD_OUT_FILE}"
Icon "${WIELD_ICON_FILE}"
SilentInstall silent
AutoCloseWindow true
WindowIcon off
RequestExecutionLevel user
ManifestDPIAware true
ManifestDPIAwareness PerMonitorV2
SetCompressor /SOLID lzma

VIProductVersion "${WIELD_VI_VERSION}"
VIFileVersion "${WIELD_VI_VERSION}"
VIAddVersionKey /LANG=1033 "ProductName" "${WIELD_DISPLAY_NAME}"
VIAddVersionKey /LANG=1033 "CompanyName" "WIELD"
VIAddVersionKey /LANG=1033 "FileDescription" "${WIELD_DISPLAY_NAME} Launcher"
VIAddVersionKey /LANG=1033 "FileVersion" "${WIELD_VERSION}"
VIAddVersionKey /LANG=1033 "ProductVersion" "${WIELD_VERSION}"
VIAddVersionKey /LANG=1033 "LegalCopyright" "Copyright (c) 2026 WIELD (MIT)"
VIAddVersionKey /LANG=1033 "OriginalFilename" "${WIELD_CHANNEL}.exe"

; Atomically self-heal `$EXEDIR\app\.venv\pyvenv.cfg` if `home` does not match `$EXEDIR\runtime\python`.
Function EnsurePyvenvHome
  Push $0
  Push $1
  Push $2
  Push $3
  Push $4
  Push $5
  Push $6

  StrCpy $0 "$EXEDIR\app\.venv\pyvenv.cfg"
  StrCpy $1 "$EXEDIR\runtime\python"
  StrCpy $2 "home = $1"

  IfFileExists "$0" 0 done

  ; First pass: check whether `home = <expected>` already matches.
  ClearErrors
  FileOpen $3 "$0" r
  IfErrors done
  StrCpy $4 "0"
  ${Do}
    FileRead $3 $5
    ${If} $5 == ""
      ${ExitDo}
    ${EndIf}
    ; Strip trailing CR/LF
    StrLen $6 $5
    ${DoWhile} $6 > 0
      IntOp $6 $6 - 1
      StrCpy $R9 $5 1 $6
      ${If} $R9 == "$\r"
      ${OrIf} $R9 == "$\n"
        StrCpy $5 $5 $6
      ${Else}
        ${ExitDo}
      ${EndIf}
    ${Loop}
    ${If} $5 == $2
      StrCpy $4 "1"
      ${ExitDo}
    ${EndIf}
  ${Loop}
  FileClose $3
  ClearErrors ; FileRead sets the sticky error flag upon reaching EOF

  ${If} $4 == "1"
    Goto done
  ${EndIf}

  ; Second pass: rewrite atomically via same-directory temp file + MoveFileExW(MOVEFILE_REPLACE_EXISTING).
  StrCpy $6 "$EXEDIR\app\.venv\.pyvenv.cfg.heal.tmp"
  ClearErrors
  FileOpen $3 "$0" r
  IfErrors done
  FileOpen $4 "$6" w
  IfErrors close_src

  StrCpy $R8 "0"
  ${Do}
    FileRead $3 $5
    ${If} $5 == ""
      ${ExitDo}
    ${EndIf}
    ; Strip trailing CR/LF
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
      FileWrite $4 "$2$\n"
      StrCpy $R8 "1"
    ${Else}
      ${StrLoc} $R9 $5 "home=" ">"
      ${If} $R9 == "0"
        FileWrite $4 "$2$\n"
        StrCpy $R8 "1"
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

  ${If} $R8 == "0"
    FileWrite $4 "$2$\n"
  ${EndIf}

  FileClose $4
  FileClose $3
  ClearErrors
  System::Call 'kernel32::MoveFileExW(w "$6", w "$0", i 1) i .r5'
  ${If} $5 == 0
    Delete "$6"
  ${EndIf}
  Goto done

close_src:
  FileClose $3

done:
  ClearErrors
  Pop $6
  Pop $5
  Pop $4
  Pop $3
  Pop $2
  Pop $1
  Pop $0
FunctionEnd

Section ""
  Call EnsurePyvenvHome

  ; Configure clean UTF-8 isolated Python environment and export launcher identity.
  System::Call 'kernel32::SetEnvironmentVariableW(w "PYTHONUTF8", w "1")'
  System::Call 'kernel32::SetEnvironmentVariableW(w "PYTHONNOUSERSITE", w "1")'
  System::Call 'kernel32::SetEnvironmentVariableW(w "WIELD_LAUNCHER_EXE", w "$EXEPATH")'
  System::Call 'kernel32::SetEnvironmentVariableW(w "WIELD_APP_VERSION", w "${WIELD_VERSION}")'
  System::Call 'kernel32::SetEnvironmentVariableW(w "PYTHONPATH", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "PYTHONHOME", p 0)'
  System::Call 'kernel32::SetEnvironmentVariableW(w "VIRTUAL_ENV", p 0)'

  StrCpy $1 "$EXEDIR\app\.venv\Scripts\pythonw.exe"
  IfFileExists "$1" 0 missing_runtime

  ${GetParameters} $R0
  ClearErrors
  ${If} $R0 == ""
    ExecWait '"$1" -I -X utf8 -m wield.entrypoint --channel ${WIELD_CHANNEL} --gui' $0
  ${Else}
    ExecWait '"$1" -I -X utf8 -m wield.entrypoint --channel ${WIELD_CHANNEL} --gui $R0' $0
  ${EndIf}

  IfErrors launch_failed
  SetErrorLevel $0
  Quit

missing_runtime:
launch_failed:
  SetErrorLevel 1
  Quit
SectionEnd
