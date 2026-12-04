#define MyAppName "PDF Vector Importer for FreeCAD"
#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\\PDFVectorImporter"
#endif

[Setup]
AppId={{35D2F41F-0EA4-4C80-8480-7B6C2ADAC327}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=BlueCollar-Systems
AppPublisherURL=https://github.com/BlueCollar-Systems/PDF-Importer-FreeCAD
; Placeholder only — [Code] resolves the real Mod path at runtime.
DefaultDirName={userappdata}\FreeCAD\v1-1\Mod\PDFVectorImporter
DisableDirPage=yes
DisableProgramGroupPage=yes
OutputDir=..\dist
OutputBaseFilename=FreeCAD-PDF-Importer-Setup_v{#MyAppVersion}
Compression=lzma
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
UsePreviousAppDir=no
; Keep uninstall metadata off the FreeCAD Mod path (avoids junction traversal).
UninstallFilesDir={userappdata}\BlueCollar Systems\PDF Vector Importer Installer
LicenseFile={#SourceDir}\LICENSE
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion notimestamp

[Code]
const
  INVALID_HANDLE_VALUE = -1;
  FILE_FLAG_BACKUP_SEMANTICS = $02000000;
  OPEN_EXISTING = 3;
  FILE_SHARE_READ = 1;
  FILE_SHARE_WRITE = 2;
  FILE_NAME_NORMALIZED = 0;

var
  ResolvedInstallDir: string;
  ExtraInstalledDirs: TArrayOfString;

function CreateFileW(lpFileName: String; dwDesiredAccess, dwShareMode: DWORD;
  lpSecurityAttributes: Integer; dwCreationDisposition, dwFlagsAndAttributes: DWORD;
  hTemplateFile: THandle): THandle;
  external 'CreateFileW@kernel32.dll stdcall setuponly';

function GetFinalPathNameByHandleW(hFile: THandle; lpszFilePath: String;
  cchFilePath: DWORD; dwFlags: DWORD): DWORD;
  external 'GetFinalPathNameByHandleW@kernel32.dll stdcall setuponly';

function CloseHandle(hObject: THandle): LongBool;
  external 'CloseHandle@kernel32.dll stdcall setuponly';

function GetFileAttributesW(lpFileName: String): Integer;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function StripExtendedPathPrefix(const Path: string): string;
begin
  Result := Path;
  if (Length(Result) >= 8) and (Copy(Result, 1, 8) = '\\?\UNC\') then
  begin
    Delete(Result, 1, 7);
    Insert('\\', Result, 1);
  end
  else if (Length(Result) >= 4) and (Copy(Result, 1, 4) = '\\?\') then
    Delete(Result, 1, 4);
end;

function ResolveRealPath(const Path: string): string;
var
  Handle: THandle;
  Buf: String;
  Len: DWORD;
begin
  Result := Path;
  if Path = '' then
    Exit;

  Handle := CreateFileW(Path, 0, FILE_SHARE_READ or FILE_SHARE_WRITE, 0,
    OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, 0);
  if Handle = INVALID_HANDLE_VALUE then
    Exit;

  try
    SetLength(Buf, 2048);
    Len := GetFinalPathNameByHandleW(Handle, Buf, 2048, FILE_NAME_NORMALIZED);
    if (Len > 0) and (Len < 2048) then
    begin
      SetLength(Buf, Len);
      Result := StripExtendedPathPrefix(Buf);
    end;
  finally
    CloseHandle(Handle);
  end;
end;

function IsReparsePoint(const Path: string): Boolean;
var
  Attributes: Integer;
begin
  Attributes := GetFileAttributesW(Path);
  Result := (Attributes <> -1) and ((Attributes and FILE_ATTRIBUTE_REPARSE_POINT) <> 0);
end;

function RemoveJunctionOrLink(const Path: string): Boolean;
var
  ResultCode: Integer;
begin
  Result := Exec(ExpandConstant('{cmd}'), '/C rmdir /Q "' + Path + '"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0);
end;

function ConfirmRemoveReparsePoint(const Path: string): Boolean;
begin
  Result := MsgBox(
    'A junction or symlink was found on the install path:' + #13#10 + Path + #13#10#13#10 +
    'Windows blocks installers from traversing untrusted junctions (error 448).' + #13#10 +
    'The installer will remove this link and continue with a normal folder install.',
    mbConfirmation, MB_OKCANCEL) = IDOK;
end;

function ClearReparsePointsUpToFreeCadRoot(const Path: string): Boolean;
var
  Current, FreeCadRoot: string;
begin
  Result := True;
  FreeCadRoot := ExpandConstant('{userappdata}\FreeCAD');
  Current := Path;

  while (CompareText(Current, FreeCadRoot) <> 0) and (Length(Current) > 3) do
  begin
    if DirExists(Current) and IsReparsePoint(Current) then
    begin
      if not ConfirmRemoveReparsePoint(Current) then
      begin
        Result := False;
        Exit;
      end;

      if not RemoveJunctionOrLink(Current) then
      begin
        MsgBox(
          'Could not remove the existing junction/link at:' + #13#10 + Current + #13#10#13#10 +
          'Remove it manually, then run the installer again.',
          mbError, MB_OK);
        Result := False;
        Exit;
      end;
    end;

    Current := ExtractFileDir(Current);
  end;
end;

function TryParseNonNegInt(const S: string; var Value: Integer): Boolean;
var
  I: Integer;
  Ch: Char;
begin
  Result := False;
  Value := 0;
  if (Length(S) = 0) or (Length(S) > 9) then
    Exit;

  for I := 1 to Length(S) do
  begin
    Ch := S[I];
    if (Ch < '0') or (Ch > '9') then
      Exit;
    Value := Value * 10 + (Ord(Ch) - Ord('0'));
  end;

  Result := True;
end;

function TryParseFreeCadVersionDir(const DirName: string; var Major, Minor: Integer): Boolean;
var
  DashPos: Integer;
  MajorStr, MinorStr: string;
begin
  Result := False;
  Major := 0;
  Minor := 0;

  if Length(DirName) < 4 then
    Exit;
  if (DirName[1] <> 'v') and (DirName[1] <> 'V') then
    Exit;

  DashPos := Pos('-', DirName);
  if (DashPos <= 2) or (DashPos >= Length(DirName)) then
    Exit;

  MajorStr := Copy(DirName, 2, DashPos - 2);
  MinorStr := Copy(DirName, DashPos + 1, Length(DirName) - DashPos);

  if not TryParseNonNegInt(MajorStr, Major) then
    Exit;
  if not TryParseNonNegInt(MinorStr, Minor) then
    Exit;

  Result := True;
end;

function DetectFreeCadModDir(): string;
var
  FreeCadRoot, LegacyMod, FallbackMod, BestDir: string;
  FindRec: TFindRec;
  Major, Minor, BestMajor, BestMinor: Integer;
  FoundVersioned: Boolean;
begin
  FreeCadRoot := ExpandConstant('{userappdata}\FreeCAD');
  LegacyMod := FreeCadRoot + '\Mod';
  FallbackMod := FreeCadRoot + '\v1-1\Mod';
  BestDir := '';
  BestMajor := -1;
  BestMinor := -1;
  FoundVersioned := False;

  if FindFirst(FreeCadRoot + '\v*-*', FindRec) then
  begin
    try
      repeat
        if ((FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) and
           TryParseFreeCadVersionDir(FindRec.Name, Major, Minor) then
        begin
          if (not FoundVersioned) or
             (Major > BestMajor) or
             ((Major = BestMajor) and (Minor > BestMinor)) then
          begin
            FoundVersioned := True;
            BestMajor := Major;
            BestMinor := Minor;
            BestDir := FindRec.Name;
          end;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;

  if FoundVersioned then
    Result := FreeCadRoot + '\' + BestDir + '\Mod'
  else if DirExists(LegacyMod) then
    Result := LegacyMod
  else
    Result := FallbackMod;
end;

function CollectAdditionalFreeCadModDirs(const PrimaryModDir: string): TArrayOfString;
var
  FreeCadRoot, LegacyMod, CandidateMod, Tmp: string;
  FindRec: TFindRec;
  Major, Minor, Count, I, J: Integer;
begin
  SetArrayLength(Result, 0);
  Count := 0;
  FreeCadRoot := ExpandConstant('{userappdata}\FreeCAD');
  LegacyMod := FreeCadRoot + '\Mod';

  if FindFirst(FreeCadRoot + '\v*-*', FindRec) then
  begin
    try
      repeat
        if ((FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) and
           TryParseFreeCadVersionDir(FindRec.Name, Major, Minor) then
        begin
          CandidateMod := FreeCadRoot + '\' + FindRec.Name + '\Mod';
          if CompareText(CandidateMod, PrimaryModDir) <> 0 then
          begin
            SetArrayLength(Result, Count + 1);
            Result[Count] := CandidateMod;
            Count := Count + 1;
          end;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;

  if DirExists(LegacyMod) and (CompareText(LegacyMod, PrimaryModDir) <> 0) then
  begin
    SetArrayLength(Result, Count + 1);
    Result[Count] := LegacyMod;
    Count := Count + 1;
  end;

  // Deterministic ordering for Ready page and completion summary.
  for I := 0 to Count - 2 do
  begin
    for J := I + 1 to Count - 1 do
    begin
      if CompareText(Result[I], Result[J]) > 0 then
      begin
        Tmp := Result[I];
        Result[I] := Result[J];
        Result[J] := Tmp;
      end;
    end;
  end;
end;

function HasReparsePointUpToFreeCadRoot(const Path: string): Boolean;
var
  Current, FreeCadRoot: string;
begin
  Result := False;
  FreeCadRoot := ExpandConstant('{userappdata}\FreeCAD');
  Current := Path;

  while (CompareText(Current, FreeCadRoot) <> 0) and (Length(Current) > 3) do
  begin
    if DirExists(Current) and IsReparsePoint(Current) then
    begin
      Result := True;
      Exit;
    end;
    Current := ExtractFileDir(Current);
  end;
end;

function CopyDirectoryTreeSafe(const SrcDir, DstDir: string): Boolean;
var
  FindRec: TFindRec;
  SrcPath, DstPath: string;
begin
  Result := True;
  if not ForceDirectories(DstDir) then
  begin
    Result := False;
    Exit;
  end;

  if FindFirst(SrcDir + '\*', FindRec) then
  begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
        begin
          SrcPath := SrcDir + '\' + FindRec.Name;
          DstPath := DstDir + '\' + FindRec.Name;
          if not IsReparsePoint(SrcPath) then
          begin
            if (FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
            begin
              if not CopyDirectoryTreeSafe(SrcPath, DstPath) then
                Result := False;
            end
            else
            begin
              if not FileCopy(SrcPath, DstPath, False) then
                Result := False;
            end;
          end;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
end;

function ExtraInstallRecordPath(): string;
begin
  Result := ExpandConstant('{userappdata}\BlueCollar Systems\PDF Vector Importer Installer\extra_install_dirs.txt');
end;

procedure SyncAdditionalFreeCadInstallDirs();
var
  PrimaryModDir, PrimaryAppDir, RealPrimaryDir, ExtraModDir, ExtraInstallDir, RealExtraDir: string;
  ExtraMods: TArrayOfString;
  I, SyncedCount: Integer;
  CanUseDir: Boolean;
begin
  SetArrayLength(ExtraInstalledDirs, 0);
  SyncedCount := 0;
  PrimaryModDir := DetectFreeCadModDir();
  PrimaryAppDir := RemoveBackslashUnlessRoot(ExpandConstant('{app}'));
  RealPrimaryDir := RemoveBackslashUnlessRoot(ResolveRealPath(PrimaryAppDir));
  ExtraMods := CollectAdditionalFreeCadModDirs(PrimaryModDir);

  for I := 0 to GetArrayLength(ExtraMods) - 1 do
  begin
    ExtraModDir := ExtraMods[I];
    ExtraInstallDir := ExtraModDir + '\PDFVectorImporter';
    if CompareText(ExtraInstallDir, PrimaryAppDir) <> 0 then
    begin
      if WizardSilent then
        CanUseDir := not HasReparsePointUpToFreeCadRoot(ExtraInstallDir)
      else
        CanUseDir := ClearReparsePointsUpToFreeCadRoot(ExtraInstallDir);

      if CanUseDir and ForceDirectories(ExtraInstallDir) then
      begin
        RealExtraDir := RemoveBackslashUnlessRoot(ResolveRealPath(ExtraInstallDir));
        if RealExtraDir = '' then
          RealExtraDir := ExtraInstallDir;
        if (CompareText(RealExtraDir, PrimaryAppDir) <> 0) and
           (CompareText(RealExtraDir, RealPrimaryDir) <> 0) and
           (CompareText(ExtractFileName(ExtraInstallDir), 'PDFVectorImporter') = 0) and
           (not HasReparsePointUpToFreeCadRoot(ExtraInstallDir)) then
        begin
          DelTree(ExtraInstallDir, True, True, True);
          if CopyDirectoryTreeSafe(PrimaryAppDir, ExtraInstallDir) then
          begin
            SetArrayLength(ExtraInstalledDirs, SyncedCount + 1);
            ExtraInstalledDirs[SyncedCount] := ExtraInstallDir;
            SyncedCount := SyncedCount + 1;
          end;
        end;
      end;
    end;
  end;

  if SyncedCount > 0 then
  begin
    ForceDirectories(ExtractFileDir(ExtraInstallRecordPath()));
    SaveStringsToFile(ExtraInstallRecordPath(), ExtraInstalledDirs, False);
  end
  else if FileExists(ExtraInstallRecordPath()) then
  begin
    DeleteFile(ExtraInstallRecordPath());
  end;
end;

function FormatInstalledTargetList(const PrimaryDir: string; const ExtraDirs: TArrayOfString): string;
var
  I: Integer;
begin
  Result := PrimaryDir;
  for I := 0 to GetArrayLength(ExtraDirs) - 1 do
    Result := Result + #13#10 + ExtraDirs[I];
end;

function EnsureRealDirectory(const Path: string): Boolean;
begin
  Result := True;
  if Path = '' then
  begin
    Result := False;
    Exit;
  end;

  if not ClearReparsePointsUpToFreeCadRoot(Path) then
  begin
    Result := False;
    Exit;
  end;

  if not DirExists(Path) then
  begin
    if not ForceDirectories(Path) then
    begin
      MsgBox(
        'Could not create install directory:' + #13#10 + Path,
        mbError, MB_OK);
      Result := False;
    end;
  end;
end;

function PrepareInstallDirectory(): Boolean;
var
  ModDir, InstallDir: string;
begin
  ModDir := DetectFreeCadModDir();
  InstallDir := ModDir + '\PDFVectorImporter';

  if not EnsureRealDirectory(InstallDir) then
  begin
    Result := False;
    Exit;
  end;

  ResolvedInstallDir := ResolveRealPath(InstallDir);
  if ResolvedInstallDir = '' then
    ResolvedInstallDir := InstallDir;

  Result := True;
end;

function InitializeSetup: Boolean;
var
  FreeCadProfileDir: string;
  ContinueInstall: Integer;
begin
  if IsAdminInstallMode then
  begin
    MsgBox(
      'Do not run this installer as Administrator.' + #13#10#13#10 +
      'Elevated installs fail with error 448 when the FreeCAD Mod path contains ' +
      'junctions (common after install-dev.ps1 or 1PDF-Importer-* cleanup).' + #13#10#13#10 +
      'Close this window and run the installer normally (double-click, no "Run as administrator").',
      mbError, MB_OK);
    Result := False;
    Exit;
  end;

  FreeCadProfileDir := ExpandConstant('{userappdata}\FreeCAD');
  if not DirExists(FreeCadProfileDir) then
  begin
    ContinueInstall := MsgBox(
      'FreeCAD user profile folder was not found at:' + #13#10 + FreeCadProfileDir + #13#10#13#10 +
      'Install FreeCAD first, then run this installer again.' + #13#10#13#10 +
      'Continue anyway?',
      mbConfirmation, MB_YESNO
    );
    if ContinueInstall <> IDYES then
    begin
      Result := False;
      Exit;
    end;
  end;

  Result := PrepareInstallDirectory();
end;

procedure InitializeWizard;
begin
  if ResolvedInstallDir <> '' then
    WizardForm.DirEdit.Text := ResolvedInstallDir;
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo,
  MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
var
  PrimaryModDir, PrimaryAppDir, Targets: string;
  ExtraMods: TArrayOfString;
  I: Integer;
begin
  Result := '';
  if MemoUserInfoInfo <> '' then
    Result := Result + MemoUserInfoInfo + NewLine + NewLine;
  PrimaryModDir := DetectFreeCadModDir();
  PrimaryAppDir := WizardDirValue;
  if PrimaryAppDir = '' then
    PrimaryAppDir := PrimaryModDir + '\PDFVectorImporter';
  ExtraMods := CollectAdditionalFreeCadModDirs(PrimaryModDir);
  Targets := Space + PrimaryAppDir;
  for I := 0 to GetArrayLength(ExtraMods) - 1 do
    Targets := Targets + NewLine + Space + ExtraMods[I] + '\PDFVectorImporter';
  Result := Result + 'FreeCAD install folder(s):' + NewLine + Targets;
  if MemoTasksInfo <> '' then
    Result := Result + NewLine + NewLine + MemoTasksInfo;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  InstalledSummary: string;
begin
  if CurStep = ssPostInstall then
    SyncAdditionalFreeCadInstallDirs();

  if (CurStep = ssPostInstall) and (not WizardSilent) then
  begin
    InstalledSummary := FormatInstalledTargetList(ExpandConstant('{app}'), ExtraInstalledDirs);
    MsgBox(
      'PDF Vector Importer was installed to:' + #13#10 + InstalledSummary + #13#10#13#10 +
      'Restart FreeCAD. This installer includes offline PyMuPDF plus exact CPython 3.10 and 3.11 fontTools runtimes under src\lib.',
      mbInformation, MB_OK
    );
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  RecordPath, FreeCadPrefix, TargetDir: string;
  SavedDirs: TArrayOfString;
  I: Integer;
begin
  if CurUninstallStep = usUninstall then
  begin
    RecordPath := ExtraInstallRecordPath();
    if FileExists(RecordPath) and LoadStringsFromFile(RecordPath, SavedDirs) then
    begin
      FreeCadPrefix := ExpandConstant('{userappdata}\FreeCAD\');
      for I := 0 to GetArrayLength(SavedDirs) - 1 do
      begin
        TargetDir := SavedDirs[I];
        if (Length(TargetDir) > Length(FreeCadPrefix)) and
           (CompareText(Copy(TargetDir, 1, Length(FreeCadPrefix)), FreeCadPrefix) = 0) and
           (CompareText(ExtractFileName(TargetDir), 'PDFVectorImporter') = 0) and
           DirExists(TargetDir) and (not HasReparsePointUpToFreeCadRoot(TargetDir)) then
        begin
          DelTree(TargetDir, True, True, True);
        end;
      end;
      DeleteFile(RecordPath);
    end;
  end;
end;
