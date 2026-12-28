<div align="center">

# Fujian Cungui Assistant (cungui)

**Hand the repetitive GIS submission work to AI. Keep your focus on planning design and key decisions.**

[简体中文](README.md) | English

[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square)](https://github.com/Linst0103/cungui-assistant)
[![ArcGIS](https://img.shields.io/badge/ArcGIS%20Desktop-10.1%E2%80%9310.8-2C7BE5?style=flat-square)](#requirements)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square)](#requirements)
[![License](https://img.shields.io/badge/License-MIT-2EA44F?style=flat-square)](LICENSE)

Built and maintained by [Linst0103](https://github.com/Linst0103) · Native Windows · Works with Major AI Agents

[Pain Points Solved](#what-repetitive-work-it-takes-off-your-plate) · [Workflow](#how-you-and-ai-work-together) · [Quick Start](#quick-start) · [Showcase](#showcase) · [Requirements](#requirements)

</div>

> [!TIP]
> **For AI Agents**: Follow [Quick Start (AI Agent)](#quick-start-ai-agent) to install and verify; see [AGENTS.md](AGENTS.md) for the repository map and maintainer contracts.

Covers both **new village plans** and **dynamic plan updates** in Fujian — from 3rd Survey drafts and standardized spatial databases to sliver review, planning tables, map export, and submission packaging. **Just tell AI what you need done; you only make the key planning calls.**

## What Repetitive Work It Takes Off Your Plate

In village planning, the real drain is rarely the design itself — it is the cascade of tedious, error-prone database rebuilds, table recalculations, and map re-exports every time a plan changes. This toolkit automates those repetitive steps locally, aligned with Fujian's village planning database standards:

| Painful Step | The Old Way | With AI + `cungui` |
|---|---|---|
| **Preparing working drafts** | Manually mapping 3rd Survey classes, overlaying Three-Zones/Three-Lines, and setting up fields | **Auto-converts land classes and overlays control boundaries**, leaving only ambiguous one-to-many parcels for your call |
| **Building spatial databases** | Re-dissolving layers, rebuilding survey areas, and fixing schema/codes by hand after every edit | **One-command standardized build** with schema and code values aligned to official QC rules |
| **Cleaning slivers (< 16 m²)** | Hunting down tiny slivers one by one inside ArcMap, checking neighbors, and merging manually | **No need to open ArcMap parcel-by-parcel** — defaults follow rules automatically, and you approve them on a visual offline workbench (even away from your ArcMap workstation) |
| **Generating planning tables** | Exporting areas repeatedly, calculating totals in spreadsheets, and copy-pasting under deadline | **One-click table generation from the spatial DB**, plus automated spatial-tabular consistency pre-checks |
| **Updates & map exports** | Manually checking redline/farmland shifts, re-exporting standard maps, and building comparison layouts | **Automated boundary conservation checks**, batch standard 3-map exports, and before/after comparison figures |
| **Submission packaging** | Hand-building folders, copying DBs, and worrying about stray or missing files | **Automated submission folder assembly and structure verification**, ready for official QC |

You can jump in at any stage — just tell AI where your data is, which step you are on, and what you need next.

## How You and AI Work Together

Both **new village plans** and **dynamic updates** follow the same split: AI handles repetitive database builds, table generation, map export, and packaging, while you focus on planning design, key approvals, and final official QC.

![Fujian Village Planning End-to-End Workflow](assets/workflow-en.svg)

- If you tweak parcels, add facility points, or adjust population later, just tell AI — it reruns only the affected downstream steps instead of starting over.

## Quick Start

**Choose an AI Agent that can access local files and run commands.** To use the bundled assistant, your client must also support Skills.
Options include **WorkBuddy**, **Doubao Work**, **Qianwen Office**, **Cursor**, **Claude Code**, and **Codex**. Follow your client's instructions to enable the Skill.

**Simply send this message to your AI Agent:**

```text
Read https://github.com/Linst0103/cungui-assistant and follow Quick Start (AI Agent) to install Fujian Cungui Assistant (confirm the install location with me first). Once installed, check my local environment and tell me what is ready and what is missing.
```

If prompted to reload the Skill, start a fresh conversation in the same workspace and send:

```text
Use fujian-cungui-assistant to verify versions and check my local environment, then tell me what is ready and what is missing.
```

Once verified, you can start right away — for example:
> "Generate the planning tables for me."

## Showcase

Examples below use the synthetic village of Taohuayuan.

### Start with a single message

After finishing edits in ArcMap, tell AI to build the database. It checks prerequisites, compiles a standardized spatial database, and packages any slivers that need your judgment.

![AI-Driven Build & Workbench Handoff](assets/showcase-verify.svg)

### Review slivers visually — without sitting in front of ArcMap

Review each parcel and its suggested merge in the offline workbench, then send your decisions back to AI for batch processing. You can review on a tablet or another computer without ArcMap. **The page contains project maps. Transfer it only to authorized devices using methods your organization approves.**

![Offline Sliver Review Workbench Demo](assets/showcase-workbench.webp)

### Batch export standard maps and update comparisons

Export the comprehensive plan, control boundary, and existing-condition maps from templates, plus before/after comparison layouts for updates — ready for your visual review.

![Automated Cartography Demo](assets/showcase-maps.webp)

## Requirements

- **Why ArcGIS Desktop 10.x?** Fujian village planning submissions currently require Personal Geodatabases (`.mdb`), which depend on ArcGIS Desktop 10.x (ArcGIS Pro alone cannot run this spatial pipeline).
- **Native Windows only** (macOS, Linux, and WSL are not supported):

| Component | Requirement | Notes |
|---|---|---|
| OS | Windows 10 / 11 | Native PowerShell |
| ArcGIS Desktop | `10.1` to `10.8` (32-bit Python 2.7 `arcpy`) | `.NET Support` (ArcObjects) required for map export |
| ACE OLEDB | Microsoft Access Database Engine | Required for `.mdb` planning table read/write |
| Windows Python 3 | `3.10+` | `Pillow` required for map export and comparison |

Run `.\cli\cungui.cmd doctor` from the toolkit root to check all prerequisites at once.

## Privacy and Dual-Zone Isolation

GIS processing runs locally. **You don't need to upload raw spatial or tabular databases to an AI model.** The toolkit stores sanitized summaries separately from private details. The bundled Skill instructs AI to read only approved information. Keep source data and approved baselines read-only and work on copies under `_cungui_work`. Writing to the final submission folder requires your explicit authorization for that operation.

<details>
<summary>View workspace and project folder isolation</summary>

```mermaid
flowchart LR
    subgraph WS["Dedicated Workspace (Reusable Across Villages)"]
        TK["cungui-toolkit/<br/>cli + scripts + workflow_rules<br/>templates + skills"]
        VL["villages/&lt;12DigitCode&gt;_&lt;VillageName&gt;/<br/>项目状态.md"]
    end

    subgraph PRJ["External Village Project Root (Local Data Zone)"]
        RAW["Raw Surveys & Approved Baselines<br/>(Read-Only in Place)"]
        WORK["_cungui_work/<br/>_inputs + Working DBs + Logs<br/>(Isolated Copy, Excluded from Submission)"]
        DELIV["Submission Package<br/>(Zero Stray Files, Ready for Official QC)"]
    end

    TK -- "Read-Only Reference / Schema Probe" --> RAW
    TK -- "Controlled Writes to Isolated Copy" --> WORK
    WORK -- "assemble & Final Check" --> DELIV
    TK -. "Track Parameters & Stage State" .-> VL
```

</details>

## Quick Start (AI Agent)

Complete installation and self-check in two steps (confirm with the user before writing local config):

### Step 1: Download, Unpack, and Place the Skill

- **Locate existing toolkit**: Check `<DedicatedWorkspaceRoot>\cungui-toolkit\cli\cungui.cmd` first, or one shallow scan of direct child folders `*\cli\cungui.cmd` (never scan the whole disk or rely on `PATH`).
- **Reuse an existing installation**: Ask the user to choose if you find multiple copies. If the toolkit and an active Skill are present, go straight to Step 2. If only the Skill is missing, enable it from the existing toolkit. Do not reinstall or upgrade automatically. Ask before replacing an existing toolkit.
- **Download release**: For a new installation or an approved version change, download the official release asset `cungui-assistant-vX.Y.Z.zip` and `SHA256SUMS.txt` from [Releases](https://github.com/Linst0103/cungui-assistant/releases) — do not fall back to GitHub's auto-generated source archive. Extract the official ZIP only after its SHA-256 matches; if the official asset is missing, the download fails, or the checksum mismatches, stop and notify the user instead of trying another package. On Windows PowerShell, use `Invoke-WebRequest -Uri <URL> -OutFile <temp_zip>` or `curl.exe -L -o <temp_zip> <URL>`.
- **Unpack without nesting**: Extract to a temp folder outside the workspace, strip the outer wrapper directory, and place directly at `<DedicatedWorkspaceRoot>\cungui-toolkit\` so `cungui-toolkit\cli\cungui.cmd` exists. Confirm `TOOLKIT_VERSION` in `cli/version.py` matches `metadata.version` in `skills/fujian-cungui-assistant/SKILL.md`.
- **Install matching Skill**: Copy `cungui-toolkit\skills\fujian-cungui-assistant` to the client's project-level Skill directory (see table below; confirm before overwriting). Ask the user to open a fresh conversation in the same workspace and send the second message.

### Step 2: Verify Version and Local Environment

1. Read `metadata.version` from the currently active `SKILL.md` (if inactive, ask the user to reopen the workspace in a fresh conversation).
2. Run read-only checks in PowerShell (substituting actual paths and version):
   ```powershell
   $ws = 'D:\CunguiWorkspace'
   $cli = 'D:\CunguiWorkspace\cungui-toolkit\cli\cungui.cmd'
   $active = '0.1.0'
   & $cli workspace status --workspace $ws --expect-version $active
   & $cli doctor
   ```
   - If `workspace status` returns `patch_diff`, note the patch difference and continue. For `incompatible` or `toolkit_missing` (exit `2`), stop and ask the user to align versions or confirm the installation path.
   - Flag `rules_modified: yes` from `doctor` for manual review; ask consent before installing missing Python packages such as Pillow.
3. Report verified versions, ready stages, and missing dependencies. Only when the user asks to initialize a village profile, run `workspace init`, `workspace state-init`, or read-only `workspace inspect-schema`.

For business workflows, follow the active `fujian-cungui-assistant` `SKILL.md` references; inspect commands via `& $cli capabilities --json` and `& $cli <command> --help`.

## Manual Installation & Reference

<details>
<summary>Offline setup and AI Agent Skill paths</summary>

1. Download `cungui-assistant-v0.1.0.zip` and `SHA256SUMS.txt` from [Releases](https://github.com/Linst0103/cungui-assistant/releases). Skip GitHub's auto-generated source archive. Verify that the SHA-256 matches before unblocking the ZIP (`Unblock-File .\cungui-assistant-v0.1.0.zip` or Properties -> Unblock).
2. Extract to `<DedicatedWorkspaceRoot>\cungui-toolkit\` (stripping any outer wrapper folder) so `cli\cungui.cmd` sits directly under `cungui-toolkit\`. When upgrading, replace only `cungui-toolkit\`.
3. Copy `cungui-toolkit\skills\fujian-cungui-assistant\` to your AI Agent's project-level Skill path (or import it in settings) and start a fresh conversation:

| `.agents` Standard | Example Path |
|---|---|
| Compatible | `<Workspace>\.agents\skills\fujian-cungui-assistant\` |
| Not compatible (e.g., WorkBuddy; follow your Agent product's own Skill path) | `<Workspace>\.workbuddy\skills\fujian-cungui-assistant\` |

</details>

<details>
<summary>Expand all 11 public commands</summary>

Run via `.\cli\cungui.cmd <command> [options]` from the toolkit root (`.\cli\cungui.cmd capabilities --json` prints the full command manifest):

| Command | Purpose |
|---|---|
| `workspace` | Workspace/version verification, village profile initialization, and read-only schema inspection |
| `doctor` | Read-only local environment prerequisite check |
| `draft` | Working draft pipeline (3rd Survey conversion, boundary overlay, planning field setup) |
| `build` | Standardized spatial database compilation and facility updates |
| `maint-probe` | Dynamic maintenance boundary conservation and reserved-space probe |
| `clean` | Sliver cleanup (`plan`, offline `workbench`, `apply`, and control `verify`) |
| `tables` | One-click planning table generation and authorized update from spatial DB |
| `verify` | Automated spatial and tabular database consistency pre-check |
| `map-export` | Standard three-map template export (plan, control boundary, existing conditions) |
| `map-compare` | Dynamic maintenance before/after comparison layout export |
| `assemble` | Submission folder assembly and structure verification |

</details>

<details>
<summary>Troubleshooting</summary>

1. **ArcGIS Python 2.7 or Python 3 not detected**: Set `CUNGUI_ARCGIS_PYTHON` (pointing to `ArcGIS10.x\python.exe`) or `CUNGUI_PYTHON` (invoke as `python`, not `python3`) and re-run `.\cli\cungui.cmd doctor`.
2. **Non-ASCII Windows temp path errors**: Set `CUNGUI_ASCII_TEMP=D:\Temp\cungui_scratch`; CLI path arguments require full Windows drive or UNC absolute paths.
3. **ACE OLEDB `.mdb` errors**: Install the Microsoft Access Database Engine matching your PowerShell bitness.
4. **ArcMap file lock failures**: Save and close ArcMap completely before re-running commands.

</details>

## Safe Use & Anti-Leak Rules

1. **Confidentiality and AI data boundary**: Separate folders do not enforce OS access permissions. By default, AI only needs file paths, names, layer/field names, and sanitized summaries — not the underlying records inside spatial or tabular databases. With cloud models, anything entering the chat context may be sent to external servers; follow your organization's confidentiality rules, never drop or paste classified files into chat, and never let AI read vector geometries or coordinates, classified spatial data, 3rd Survey or Three-Zones-Three-Lines feature details, real project attribute tables, or private details. Users bear full responsibility for any data leak caused by overriding these boundaries.
2. **Probabilistic AI behavior and backups**: AI Agents are probabilistic and may misinterpret instructions or modify/delete local files unexpectedly. Although this toolkit adds safeguards via read-only source references, `_cungui_work` copy isolation, and human confirmation gates, they do not replace your own backups. Always keep independent backups of source data, approved baselines, and important working drafts, and never let AI make irreversible edits or deletions directly on original files; users bear responsibility for any data loss resulting from missing backups or direct edits to originals.
3. **Never upload real data to GitHub Issues**: Never attach real village `.gdb`, `.mdb`, `.mxd`, `.shp`, CAD files, or submission packages, and never paste real village names, 12-digit codes, coordinates, or internal paths. Share only anonymized `doctor`/command outputs, toolkit version, and ArcGIS version. Report security issues or accidental exposure privately per [SECURITY.md](SECURITY.md).

## License and Disclaimer

- **License**: Original code, docs, templates, Skill, and declarative `workflow_rules/` are licensed under the **MIT License** — see [LICENSE](LICENSE).
- **Third-Party Notices & Trademarks**: Bundled Leaflet 1.9.4 (BSD 2-Clause) is documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Local dependencies (ArcGIS Desktop, ACE OLEDB, Pillow) are not redistributed. All third-party product names and trademarks mentioned belong to their respective owners and imply no affiliation or endorsement.
- **Disclaimer**: This is an independent open-source helper tool and is not affiliated with, authorized by, or endorsed by any competent authority or official QC software vendor. Always rely on current published official QC standards as the sole authoritative reference.
- **Changelog**: See [CHANGELOG.md](CHANGELOG.md).
