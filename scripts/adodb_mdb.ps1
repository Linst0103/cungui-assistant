# ASCII-only PowerShell helper for the planning-table generator.
# Modes (driven by a UTF-8 JSON job file, so no Chinese ever appears in argv):
#   dump       - read grouped area sums from the spatial geodatabase
#   write      - backup the table mdb, clear GHZBB/KJGNJGTZB, insert rows, read back
#   recentproj - fixed single-table write for `tables recent-projects`: back up,
#                insert (or delete + insert) bound parameters in one transaction,
#                verify the stored rows as a multiset, commit, then re-read
#                read-only. Never accepts SQL or a table name from the job's data.
#   columns    - read-only column schema of every user table (job key: db);
#                used by the R10 preflight and T19 structure gates
#   readtables - read-only full row dump of named tables (job key: db);
#                used by T19 pairing-freshness comparison
#   xlsrows    - read-only full dump of every worksheet of an Excel 97-2003
#                workbook (job key: xls); used to read the official checker's
#                record workbook. All cells come back as text.
#   probe      - doctor-only ACE probe: build a throwaway MDB inside the
#                caller's exclusive temp root, read the schema, write two
#                controlled rows, read them back read-only, and prove a
#                read-only connection refuses a write. Never touches a
#                project library.
# Results are written as UTF-8 JSON to the output path given in the job file.
param(
    [Parameter(Mandatory = $true)][string]$JobFile
)

$ErrorActionPreference = 'Stop'
$job = Get-Content -Raw -Encoding UTF8 $JobFile | ConvertFrom-Json
$out = @{ ok = $false }

function Open-Conn([string]$path, [switch]$ReadOnly) {
    # -ReadOnly adds Mode=Read so ACE itself rejects any write (used for the
    # spatial geodatabase, which must never be modified).
    $c = New-Object -ComObject ADODB.Connection
    $cs = "Provider=Microsoft.ACE.OLEDB.12.0;Data Source=$path;"
    if ($ReadOnly) { $cs = $cs + "Mode=Read;" }
    $c.Open($cs)
    return $c
}

function Exec-Rows($c, [string]$sql) {
    $rs = $c.Execute($sql)
    $rows = @()
    while (-not $rs.EOF) {
        $o = @{}
        foreach ($f in $rs.Fields) { $o[$f.Name] = $f.Value }
        $rows += $o
        $rs.MoveNext()
    }
    $rs.Close()
    return ,$rows   # comma prevents PowerShell from unwrapping a single-row array
}

function Read-SheetText($c, [string]$name) {
    # Every cell as text, DBNull as '': the checker's record workbook mixes
    # numbers, booleans and text in one column, and text keeps the JSON small
    # and the Python side free of Decimal/Bool quirks. Read-only by nature.
    $rs = $c.Execute("SELECT * FROM [" + $name + "]")
    $rows = @()
    while (-not $rs.EOF) {
        $o = @{}
        foreach ($f in $rs.Fields) {
            $v = $f.Value
            if ($v -is [System.DBNull]) { $o[$f.Name] = '' }
            elseif ($v -is [bool]) { if ($v) { $o[$f.Name] = 'True' } else { $o[$f.Name] = 'False' } }
            else { $o[$f.Name] = [string]$v }
        }
        $rows += $o
        $rs.MoveNext()
    }
    $rs.Close()
    return ,$rows
}

function SqlLit($v) {
    if ($null -eq $v) { return 'NULL' }
    if ($v -is [bool]) { return [int]$v }
    if ($v -is [double] -or $v -is [single] -or $v -is [decimal]) {
        return $v.ToString('R', [System.Globalization.CultureInfo]::InvariantCulture)
    }
    if ($v -is [int] -or $v -is [long]) { return $v.ToString([System.Globalization.CultureInfo]::InvariantCulture) }
    return "'" + ($v.ToString() -replace "'", "''") + "'"
}

function Read-Table($c, [string]$name) {
    # Fresh (ArcPy-built) tables have the GDB-managed OBJECTID key; legacy
    # libraries carry a required OBJECTID_1 instead. Try the legacy key
    # first, fall back so the same readback works on both.
    try {
        return Exec-Rows $c ("SELECT * FROM [" + $name + "] ORDER BY OBJECTID_1")
    }
    catch {
        return Exec-Rows $c ("SELECT * FROM [" + $name + "] ORDER BY OBJECTID")
    }
}

function Row-Values($stored, $cols) {
    # Business values of one stored row, in the caller's column order. $null and
    # DBNull are kept as they are: the comparison below must tell "empty cell"
    # apart from the text '' instead of flattening both into one string.
    $values = @()
    for ($i = 0; $i -lt $cols.Count; $i++) { $values += ,$stored[[string]$cols[$i].name] }
    return ,$values
}

function Cell-Match($want, $got, [string]$type) {
    # Structural per-cell comparison. NULL matches only NULL; text is compared
    # as text; numbers are compared as numbers. Never concatenated, so two
    # different rows can not collide through a separator.
    #
    # Text is trimmed on BOTH sides: Jet pads fixed-length columns on read, so
    # the stored copy can carry trailing blanks the submitted value never had.
    # Trimming only the stored side would make a submitted value that itself
    # ends with a space ("note ") impossible to match - a legal original value
    # would be rolled back. Same rule as the Python side (_recent_cell_equal)
    # and the test double.
    $wantNull = ($null -eq $want) -or ($want -is [System.DBNull])
    $gotNull = ($null -eq $got) -or ($got -is [System.DBNull])
    if ($wantNull -or $gotNull) { return ($wantNull -and $gotNull) }
    if ($type -eq 'DOUBLE') {
        try { return ([double]$want) -eq ([double]$got) } catch { return $false }
    }
    if ($type -eq 'SHORT' -or $type -eq 'LONG') {
        try { return ([long]$want) -eq ([long]$got) } catch { return $false }
    }
    return ([string]$want).TrimEnd(' ') -eq ([string]$got).TrimEnd(' ')
}

function Values-Equal($want, $got, $cols) {
    $w = @($want)
    $g = @($got)
    if ($w.Count -ne $g.Count) { return $false }
    for ($i = 0; $i -lt $cols.Count; $i++) {
        if (-not (Cell-Match $w[$i] $g[$i] ([string]$cols[$i].esriType))) { return $false }
    }
    return $true
}

function Multiset-Match($wantRows, $gotRows, $cols) {
    # Same rows in any physical order, duplicates kept: each wanted row consumes
    # exactly one unused stored row.
    # Windows PowerShell 5.1 throws ArgumentException ("parameter type mismatch")
    # from @() when the input is a List[object] whose items are arrays, so both
    # sides stay plain arrays and are read by index here.
    $want = $wantRows
    $got = $gotRows
    if ($want.Count -ne $got.Count) { return $false }
    $used = New-Object 'bool[]' $got.Count
    foreach ($w in $want) {
        $hit = -1
        for ($j = 0; $j -lt $got.Count; $j++) {
            if ($used[$j]) { continue }
            if (Values-Equal $w $got[$j] $cols) { $hit = $j; break }
        }
        if ($hit -lt 0) { return $false }
        $used[$hit] = $true
    }
    return $true
}

function File-Sha256([string]$path) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($path)
    try { $bytes = $sha.ComputeHash($stream) } finally { $stream.Dispose(); $sha.Dispose() }
    return ([System.BitConverter]::ToString($bytes) -replace '-', '')
}

function Remove-Own-Backup([string]$path) {
    # Drops the copy this run just made when it did not verify: a backup that
    # does not match the version checked a moment ago is not a restore point,
    # and leaving it behind would look like one. Only this run's own path is
    # touched - the path was checked absent right before the copy, so a regular
    # file there now is this run's copy. Returns $true when nothing of this run
    # is left; a failed removal is reported by the caller as 'unknown' instead
    # of hiding the stop reason.
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $true }
    try { [System.IO.File]::Delete($path) } catch { return $false }
    return (-not (Test-Path -LiteralPath $path))
}

function Num($v) {
    if ($null -eq $v) { return $null }
    return [double]$v
}

try {
    if ($job.mode -eq 'dump') {
        $c = Open-Conn $job.spatialDb -ReadOnly
        $L = $job.layers
        $out.ghGroups = Exec-Rows $c ("SELECT GHDLBM, SSBJLX, GHDLMC, COUNT(*) AS N, SUM(GHDLMJ) AS MJ, SUM(Shape_Area) AS A " +
            "FROM [" + $L.ghdltb + "] GROUP BY GHDLBM, SSBJLX, GHDLMC")
        $out.jqGroups = Exec-Rows $c ("SELECT JQDLBM, IIF(INSTR(BZ,'Z')>0, 1, 0) AS ZF, COUNT(*) AS N, SUM(TBDLMJ) AS MJ, SUM(KCMJ) AS KMJ, SUM(Shape_Area) AS A " +
            "FROM [" + $L.jqdltb + "] GROUP BY JQDLBM, IIF(INSTR(BZ,'Z')>0, 1, 0)")
        $out.gkGroups = Exec-Rows $c ("SELECT GKBJLXDM, SUM(Shape_Area) AS A FROM [" + $L.gkbj + "] GROUP BY GKBJLXDM")
        $out.cjdcq = Exec-Rows $c ("SELECT COUNT(*) AS N, SUM(SHAPE_Area) AS A FROM [" + $L.cjdcq + "]")
        $out.cjdcqZldwdm = Exec-Rows $c ("SELECT DISTINCT ZLDWDM FROM [" + $L.cjdcq + "] WHERE ZLDWDM IS NOT NULL")
        $out.jqZldwmc = Exec-Rows $c ("SELECT DISTINCT ZLDWMC FROM [" + $L.jqdltb + "] WHERE ZLDWMC IS NOT NULL")
        $out.mjMismatch = Exec-Rows $c ("SELECT COUNT(*) AS N FROM [" + $L.ghdltb + "] " +
            "WHERE GHDLMJ IS NULL OR ROUND(GHDLMJ,2) <> ROUND(Shape_Area,2)")
        $c.Close()
        $out.ok = $true
    }
    elseif ($job.mode -eq 'write') {
        $tableDb = $job.tableDb
        if (-not $job.skipBackup) {
            if ($job.backupPath) {
                # The caller (py3) picked a name that does not exist yet, so a
                # re-run inside the same second cannot overwrite the previous
                # pre-write backup. Refuse rather than overwrite if it appeared.
                $backup = $job.backupPath
                if (Test-Path -LiteralPath $backup) {
                    throw "backup path already exists: $backup"
                }
            }
            else {
                $ts = Get-Date -Format 'yyyyMMdd_HHmmss'
                $dir = [System.IO.Path]::GetDirectoryName($tableDb)
                $name = [System.IO.Path]::GetFileNameWithoutExtension($tableDb)
                $backup = Join-Path $dir ($name + '_backup_' + $ts + '.mdb')
                $counter = 1
                while (Test-Path -LiteralPath $backup) {
                    $counter++
                    $backup = Join-Path $dir ($name + '_backup_' + $ts + '_' + $counter + '.mdb')
                }
            }
            $srcHash = File-Sha256 $tableDb
            try {
                [System.IO.File]::Copy($tableDb, $backup, $false)
            }
            catch {
                $win32 = $_.Exception.HResult -band 0xFFFF
                if (($win32 -ne 80) -and ($win32 -ne 183) -and (Test-Path -LiteralPath $backup)) {
                    if (Remove-Own-Backup $backup) { $out.Remove('backup') }
                    else { $out.backup = 'unknown' }
                }
                throw
            }
            try {
                $backupHash = File-Sha256 $backup
                $afterSrcHash = File-Sha256 $tableDb
                if (($backupHash -ne $srcHash) -or ($srcHash -ne $afterSrcHash)) {
                    throw "backup verification failed: hash mismatch for $backup"
                }
            }
            catch {
                if (Remove-Own-Backup $backup) { $out.Remove('backup') }
                else { $out.backup = 'unknown' }
                throw
            }
            $out.backup = $backup
        }

        $data = Get-Content -Raw -Encoding UTF8 $job.dataJson | ConvertFrom-Json
        $c = Open-Conn $tableDb
        $c.BeginTrans() | Out-Null
        try {
            # clear target tables (JQJSXMJHB is left untouched)
            $c.Execute('DELETE FROM GHZBB') | Out-Null
            $c.Execute('DELETE FROM KJGNJGTZB') | Out-Null

            # GHZBB
            $objId = 1
            $usedObjId = $false
            foreach ($r in $data.ghzbb) {
                $cols = 'XZQDM,XZQMC,ZBMC,ZBSX,ZBDW,XZJQN,GHMBN'
                $vals = (SqlLit $r.XZQDM), (SqlLit $r.XZQMC), (SqlLit $r.ZBMC), (SqlLit $r.ZBSX), (SqlLit $r.ZBDW), (SqlLit (Num $r.XZJQN)), (SqlLit (Num $r.GHMBN)) -join ','
                $sql = "INSERT INTO GHZBB ($cols) VALUES ($vals)"
                try {
                    $c.Execute($sql) | Out-Null
                }
                catch {
                    if (-not $usedObjId) {
                        # OBJECTID_1 may be a required non-autonumber key: retry with explicit values
                        $usedObjId = $true
                        $sql = "INSERT INTO GHZBB (OBJECTID_1,$cols) VALUES ($objId,$vals)"
                        $c.Execute($sql) | Out-Null
                    }
                    else { throw }
                }
                $objId++
            }
            $out.ghzbbInserted = $objId - 1

            # KJGNJGTZB
            $objId = 1
            $usedObjIdKj = $false
            foreach ($r in $data.kjgnjgtzb) {
                $cols = 'XZQDM,XZQMC,YDLXBM,YDLXMC,JQXZNMJ,JQXZNBZ,GHMBNMJ,GHMBNBZ,GHQNMJZJ'
                $vals = (SqlLit $r.XZQDM), (SqlLit $r.XZQMC), (SqlLit $r.YDLXBM), (SqlLit $r.YDLXMC), (SqlLit (Num $r.JQXZNMJ)), (SqlLit (Num $r.JQXZNBZ)), (SqlLit (Num $r.GHMBNMJ)), (SqlLit (Num $r.GHMBNBZ)), (SqlLit (Num $r.GHQNMJZJ)) -join ','
                $sql = "INSERT INTO KJGNJGTZB ($cols) VALUES ($vals)"
                try {
                    $c.Execute($sql) | Out-Null
                }
                catch {
                    if (-not $usedObjIdKj) {
                        $usedObjIdKj = $true
                        $sql = "INSERT INTO KJGNJGTZB (OBJECTID_1,$cols) VALUES ($objId,$vals)"
                        $c.Execute($sql) | Out-Null
                    }
                    else { throw }
                }
                $objId++
            }
            $out.kjInserted = $objId - 1
            $c.CommitTrans()
        }
        catch {
            $c.RollbackTrans()
            throw
        }

        $out.readback = @{
            ghzbb = Read-Table $c 'GHZBB'
            kj    = Read-Table $c 'KJGNJGTZB'
        }
        $c.Close()
        $out.ok = $true
    }
    elseif ($job.mode -eq 'recentproj') {
        # Fixed single-table write for `tables recent-projects`. The caller fixes
        # the table name, the column order, the action and this run's expected
        # library version; this branch never accepts SQL text, never runs DDL and
        # never touches another table. Every value is bound as a parameter.
        #
        # Version binding: $job.dbSha256 is the hash the caller sampled together
        # with the key -> old-row snapshot. It is re-checked before the backup and
        # again right before the write connection is opened. The authoritative
        # guard is the structural re-read of every old row (keys and values, not
        # just the row count) inside the transaction: Jet keeps the .mdb locked
        # exclusively while a transaction is open, so hashing the file from
        # inside the transaction is not possible (measured on this host).
        #
        # Outcome contract (all delivered as ok:true; a definite stop is not a
        # channel failure): committed=true only after CommitTrans() returned;
        # committed=false with dmlStarted=false means nothing was written;
        # committed=false with dmlStarted=true means the transaction was rolled
        # back; commitUnknown=true means neither commit nor rollback could be
        # confirmed and the caller must not guess.
        $tableDb = [string]$job.db
        $table = [string]$job.table
        $cols = @($job.columns)
        $rows = @($job.rows)
        $action = [string]$job.action
        # Container key: the caller accepts only a library-assigned autonumber
        # OBJECTID, so the key column is never inserted here - the database
        # allocates it. $keyName is the comparison key inside the transaction.
        $keyName = [string]$job.keyName
        $oldKeys = @($job.oldKeys)
        $oldRows = @($job.oldRows)
        $wantHash = [string]$job.dbSha256

        $backup = $null
        $conn = $null
        $dmlStarted = $false
        $commitAttempted = $false

        try {
            # 1) The source must still be the version the caller sampled.
            if ($wantHash -and ((File-Sha256 $tableDb) -ne $wantHash)) {
                $out.stopStage = 'version'
                throw 'target library changed since the pre-write check'
            }

            # 2) Backup first: a write must never start without this run's
            # pre-write copy, and a copy that does not verify is removed again
            # (a wrong-version copy is not a restore point the caller may use).
            # File.Copy(..., $false) refuses to overwrite.
            if ($job.backupPath) {
                $backup = [string]$job.backupPath
                if (Test-Path -LiteralPath $backup) {
                    $out.stopStage = 'backup'
                    throw 'backup path already exists'
                }
                [System.IO.File]::Copy($tableDb, $backup, $false)
                $out.backup = $backup
                $backupHash = File-Sha256 $backup
                if ($backupHash -ne (File-Sha256 $tableDb)) {
                    $out.stopStage = 'backup'
                    if (Remove-Own-Backup $backup) { $out.Remove('backup') }
                    else { $out.backup = 'unknown' }
                    throw 'backup does not match the pre-write source'
                }
                if ($wantHash -and $backupHash -ne $wantHash) {
                    $out.stopStage = 'backup'
                    if (Remove-Own-Backup $backup) { $out.Remove('backup') }
                    else { $out.backup = 'unknown' }
                    throw 'backup is not the expected version'
                }
            }

            # 3) Last hash check before the write connection is taken.
            if ($wantHash -and ((File-Sha256 $tableDb) -ne $wantHash)) {
                $out.stopStage = 'version'
                throw 'target library changed before the write connection was opened'
            }

            $conn = Open-Conn $tableDb
            $conn.BeginTrans() | Out-Null

            # Inside the transaction, before any DML: re-read every old row and
            # compare it structurally - same keys, same values, same NULL-ness.
            # Row count alone would miss "same count, one value changed".
            $before = Exec-Rows $conn ("SELECT * FROM [" + $table + "]")
            if (@($before).Count -ne @($oldRows).Count) {
                $out.stopStage = 'rows'
                throw 'target table row count changed since the pre-write check'
            }
            $byKey = @{}
            foreach ($stored in $before) {
                $keyValue = $stored[$keyName]
                if ($null -eq $keyValue -or $keyValue -is [System.DBNull]) {
                    $out.stopStage = 'rows'
                    throw 'existing row has an empty container key'
                }
                $keyText = [string]$keyValue
                if ($byKey.ContainsKey($keyText)) {
                    $out.stopStage = 'rows'
                    throw 'existing container key is not unique'
                }
                $byKey[$keyText] = $stored
            }
            for ($i = 0; $i -lt $oldKeys.Count; $i++) {
                $keyText = [string]$oldKeys[$i]
                if (-not $byKey.ContainsKey($keyText)) {
                    $out.stopStage = 'rows'
                    throw 'target table keys changed since the pre-write check'
                }
                if (-not (Values-Equal @($oldRows[$i]) (Row-Values $byKey[$keyText] $cols) $cols)) {
                    $out.stopStage = 'rows'
                    throw 'target table values changed since the pre-write check'
                }
            }

            if ($action -eq 'replace') {
                $dmlStarted = $true
                $conn.Execute("DELETE FROM [" + $table + "]") | Out-Null
            }

            $names = @()
            foreach ($col in $cols) { $names += [string]$col.name }
            $sql = 'INSERT INTO [' + $table + '] (' +
                ((@($names) | ForEach-Object { '[' + $_ + ']' }) -join ',') +
                ') VALUES (' + ((@($names) | ForEach-Object { '?' }) -join ',') + ')'

            foreach ($row in $rows) {
                $values = @($row)
                $cmd = New-Object -ComObject ADODB.Command
                try {
                    $cmd.ActiveConnection = $conn
                    $cmd.CommandText = $sql
                    $cmd.CommandType = 1
                    for ($i = 0; $i -lt $cols.Count; $i++) {
                        $type = [string]$cols[$i].esriType
                        $value = $values[$i]
                        if ($null -eq $value) { $value = [System.DBNull]::Value }
                        if ($type -eq 'DOUBLE') {
                            if (-not ($value -is [System.DBNull])) { $value = [double]$value }
                            $cmd.Parameters.Append($cmd.CreateParameter('v', 5, 1, 0, $value)) | Out-Null
                        }
                        elseif ($type -eq 'SHORT') {
                            if (-not ($value -is [System.DBNull])) { $value = [int16]$value }
                            $cmd.Parameters.Append($cmd.CreateParameter('v', 2, 1, 0, $value)) | Out-Null
                        }
                        elseif ($type -eq 'LONG') {
                            if (-not ($value -is [System.DBNull])) { $value = [int]$value }
                            $cmd.Parameters.Append($cmd.CreateParameter('v', 3, 1, 0, $value)) | Out-Null
                        }
                        else {
                            if (-not ($value -is [System.DBNull])) { $value = [string]$value }
                            $cmd.Parameters.Append($cmd.CreateParameter('v', 202, 1, [int]$cols[$i].length, $value)) | Out-Null
                        }
                    }
                    $dmlStarted = $true
                    $cmd.Execute() | Out-Null
                }
                finally {
                    [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($cmd)
                }
            }

            # Verify inside the transaction, before commit. Keys must be present
            # and unique; append keeps every old row untouched and compares only
            # the new rows with the submitted list; replace compares the whole
            # business content with the same submitted list ($rows). Both are
            # multiset comparisons (duplicates kept, physical order irrelevant)
            # done cell by cell, never by joining values into one string.
            $after = Exec-Rows $conn ("SELECT * FROM [" + $table + "]")
            $afterByKey = @{}
            foreach ($stored in $after) {
                $keyValue = $stored[$keyName]
                if ($null -eq $keyValue -or $keyValue -is [System.DBNull]) {
                    throw 'container key is empty'
                }
                $keyText = [string]$keyValue
                if ($afterByKey.ContainsKey($keyText)) { throw 'container key is not unique' }
                $afterByKey[$keyText] = $stored
            }
            if ($action -eq 'replace') {
                $storedRows = @()
                foreach ($stored in $after) { $storedRows += ,(Row-Values $stored $cols) }
                if (-not (Multiset-Match $rows $storedRows $cols)) {
                    throw 'stored rows do not match the submitted list'
                }
            }
            else {
                for ($i = 0; $i -lt $oldKeys.Count; $i++) {
                    $keyText = [string]$oldKeys[$i]
                    if (-not $afterByKey.ContainsKey($keyText)) {
                        throw 'append lost an existing row'
                    }
                    if (-not (Values-Equal @($oldRows[$i]) (Row-Values $afterByKey[$keyText] $cols) $cols)) {
                        throw 'append changed an existing row'
                    }
                }
                $oldKeyText = @{}
                foreach ($k in $oldKeys) { $oldKeyText[[string]$k] = $true }
                $newRows = @()
                foreach ($stored in $after) {
                    if (-not $oldKeyText.ContainsKey([string]$stored[$keyName])) {
                        $newRows += ,(Row-Values $stored $cols)
                    }
                }
                if (-not (Multiset-Match $rows $newRows $cols)) {
                    throw 'appended rows do not match the submitted list'
                }
            }

            $commitAttempted = $true
            $conn.CommitTrans()
            $out.committed = $true
        }
        catch {
            # A definite outcome is still a delivered result: the caller maps it
            # to exit 3, so it must not look like a channel failure.
            $out.error = $_.Exception.Message
            if ($_.Exception.InnerException) { $out.errorInner = $_.Exception.InnerException.Message }
            $out.dmlStarted = $dmlStarted
            if ($commitAttempted) {
                # CommitTrans() itself failed: whether it took effect is unknown.
                $out.commitUnknown = $true
                if ($null -ne $conn) {
                    try { $conn.RollbackTrans() } catch { }
                }
            }
            else {
                $out.committed = $false
                if ($null -ne $conn) {
                    try { $conn.RollbackTrans() }
                    catch { $out.commitUnknown = $true }
                }
            }
        }
        finally {
            if ($null -ne $conn) {
                if ($conn.State -eq 1) { $conn.Close() }
                [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($conn)
            }
        }

        # Commit facts and the post-commit read-only re-read are reported
        # separately: success of the INSERT is not the success criterion.
        if ($out.committed -eq $true) {
            $ro = $null
            try {
                $ro = Open-Conn $tableDb -ReadOnly
                $out.readback = Exec-Rows $ro ("SELECT * FROM [" + $table + "]")
            }
            catch {
                $out.readbackError = $_.Exception.Message
            }
            finally {
                if ($null -ne $ro) {
                    if ($ro.State -eq 1) { $ro.Close() }
                    [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($ro)
                }
            }
        }
        $out.ok = $true
    }
    elseif ($job.mode -eq 'columns') {
        # Read-only: Mode=Read so ACE itself rejects any write. adSchemaColumns
        # (4) enumerates every column of every table, system tables included;
        # callers filter system tables on their side.
        $c = Open-Conn $job.db -ReadOnly
        $schema = $c.OpenSchema(4)
        $cols = @()
        while (-not $schema.EOF) {
            $o = @{}
            foreach ($f in $schema.Fields) { $o[$f.Name] = $f.Value }
            $cols += $o
            $schema.MoveNext()
        }
        $schema.Close()
        $out.columns = $cols
        if ($c.State -eq 1) { $c.Close() }
        $out.ok = $true
    }
    elseif ($job.mode -eq 'readtables') {
        # Read-only full row dump of the named tables (T19 uses GHZBB,
        # KJGNJGTZB, JQJSXMJHB). No ORDER BY: the caller sorts, because the
        # key column name differs between fresh (OBJECTID) and legacy
        # (OBJECTID_1) libraries.
        $c = Open-Conn $job.db -ReadOnly
        $tables = @{}
        foreach ($t in $job.tables) {
            $tables[$t] = Exec-Rows $c ("SELECT * FROM [" + $t + "]")
        }
        $out.tables = $tables
        if ($c.State -eq 1) { $c.Close() }
        $out.ok = $true
    }
    elseif ($job.mode -eq 'xlsrows') {
        # Read-only dump of every worksheet (HDR=YES: first row is the header;
        # IMEX=1: mixed-type columns stay text). The workbook is the official
        # checker's output, so this path never writes and never creates an
        # .ldb side file of its own.
        $c = New-Object -ComObject ADODB.Connection
        $cs = "Provider=Microsoft.ACE.OLEDB.12.0;Data Source=$($job.xls);" +
              "Extended Properties=""Excel 8.0;HDR=YES;IMEX=1"";"
        $c.Open($cs)
        $schema = $c.OpenSchema(20)
        $sheets = @()
        while (-not $schema.EOF) {
            if ($schema.Fields.Item('TABLE_TYPE').Value -eq 'TABLE') {
                $sheets += [string]$schema.Fields.Item('TABLE_NAME').Value
            }
            $schema.MoveNext()
        }
        $schema.Close()
        $data = @{}
        foreach ($name in $sheets) { $data[$name] = Read-SheetText $c $name }
        if ($c.State -eq 1) { $c.Close() }
        $out.sheets = $sheets
        $out.data = $data
        $out.ok = $true
    }
    elseif ($job.mode -eq 'probe') {
        # Doctor-only. Every step is caught on its own so the caller gets a
        # per-step verdict instead of one opaque failure; $out.ok only means
        # "the probe ran and delivered results", never "the environment
        # passed". The probe builds its own throwaway library inside the
        # exclusive root the caller created and refuses anything else: no
        # project database, no historical library, no reuse of the business
        # write path.
        $probe = @{
            create        = @{ ok = $false }
            read          = @{ ok = $false }
            write         = @{ ok = $false }
            readback      = @{ ok = $false }
            readOnlyWrite = @{ rejected = $false }
            # Bitness of this process. The caller never infers it from the
            # executable name; it is reported as a fact, not used as a gate.
            is64          = [Environment]::Is64BitProcess
        }
        $table = 'CUNGUI_DOCTOR_PROBE'
        $dbPath = [string]$job.db
        $root = [string]$job.root
        $full = [System.IO.Path]::GetFullPath($dbPath)
        $fullRoot = [System.IO.Path]::GetFullPath($root)
        if ($fullRoot.Length -eq 0 -or -not $full.StartsWith($fullRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw 'probe database must live inside the caller-provided temp root'
        }

        try {
            if (Test-Path -LiteralPath $dbPath) { throw 'probe database already exists' }
            $catalog = New-Object -ComObject ADOX.Catalog
            try {
                # ADOX only builds the container for this self-check; it is not
                # a new business dependency of tables/verify.
                $catalog.Create("Provider=Microsoft.ACE.OLEDB.12.0;Data Source=$dbPath;")
            }
            finally { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($catalog) }
            $probe.create.ok = $true
        }
        catch { $probe.create.error = $_.Exception.Message }

        if ($probe.create.ok) {
            # Read capability, independent of the write path: open the fresh
            # container read-only and enumerate its schema.
            $r = $null
            try {
                $r = Open-Conn $dbPath -ReadOnly
                $schema = $r.OpenSchema(4)
                $probe.read.columns = $schema.Fields.Count
                $schema.Close()
                $probe.read.ok = $true
            }
            catch { $probe.read.error = $_.Exception.Message }
            finally {
                if ($null -ne $r) {
                    if ($r.State -eq 1) { $r.Close() }
                    [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($r)
                }
            }
        }

        if ($probe.create.ok) {
            $w = $null
            try {
                $w = Open-Conn $dbPath
                $w.Execute("CREATE TABLE [$table] (PID LONG PRIMARY KEY, LABEL TEXT(64), AMOUNT DOUBLE)") | Out-Null
                foreach ($row in $job.rows) {
                    # (Num ...) mirrors the business write mode: numbers coming
                    # from the job JSON are Decimal after ConvertFrom-Json, and
                    # SqlLit's round-trip format only works on a Double.
                    $w.Execute("INSERT INTO [$table] (PID,LABEL,AMOUNT) VALUES (" +
                        (SqlLit $row.PID) + "," + (SqlLit $row.LABEL) + "," + (SqlLit (Num $row.AMOUNT)) + ")") | Out-Null
                }
                $probe.write.ok = $true
            }
            catch { $probe.write.error = $_.Exception.Message }
            finally {
                if ($null -ne $w) {
                    if ($w.State -eq 1) { $w.Close() }
                    [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($w)
                }
            }
        }

        if ($probe.write.ok) {
            # Read the written rows back through a fresh read-only connection,
            # then prove that connection refuses a write.
            $ro = $null
            try {
                $ro = Open-Conn $dbPath -ReadOnly
                $probe.readback.rows = Exec-Rows $ro ("SELECT PID, LABEL, AMOUNT FROM [" + $table + "] ORDER BY PID")
                $probe.readback.ok = $true
                try {
                    $ro.Execute("INSERT INTO [$table] (PID,LABEL,AMOUNT) VALUES (99,'probe',0)") | Out-Null
                    $probe.readOnlyWrite.rejected = $false
                }
                catch { $probe.readOnlyWrite.rejected = $true }
            }
            catch { $probe.readback.error = $_.Exception.Message }
            finally {
                if ($null -ne $ro) {
                    if ($ro.State -eq 1) { $ro.Close() }
                    [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($ro)
                }
            }
        }

        $out.probe = $probe
        $out.ok = $true
    }
    else {
        throw "unknown mode: $($job.mode)"
    }
}
catch {
    $out.ok = $false
    $out.error = $_.Exception.Message
    if ($_.Exception.InnerException) { $out.errorInner = $_.Exception.InnerException.Message }
}

$json = $out | ConvertTo-Json -Depth 6
try {
    [System.IO.File]::WriteAllText($job.outJson, $json, (New-Object System.Text.UTF8Encoding($false)))
}
catch {
    [Console]::Error.WriteLine('CUNGUI_ACE_RESULT_WRITE_FAILED')
    exit 1
}
if (-not $out.ok) { exit 1 }
