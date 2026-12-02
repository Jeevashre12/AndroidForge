#!/usr/bin/env python3
"""AndroidForge — Build Project.

Reads detection + setup JSON and runs the appropriate build command(s) for the
project. The script is non-destructive to the original source ZIP: workspace-only
Gradle resolution fixes are applied to the extracted project before building.

Strategy:
  1. Repair the known Kotlin Android plugin ID/repository configuration in the
     extracted workspace.
  2. If Flutter → `flutter pub get` then `flutter build apk`.
  3. Otherwise → run gradle tasks (assembleDebug, assembleRelease, bundleDebug)
     in order until one succeeds.
  4. If the gradle wrapper is missing/corrupt, regenerate it with
     `gradle wrapper --gradle-version <X>` first.
  5. On success, write the produced command + log path to GITHUB_OUTPUT.
  6. On failure, exit non-zero so the workflow runs the diagnosis step.

The build is run inside the project root directory and inherits the runner's
PATH (which includes the JDK and Gradle installed by previous workflow steps).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def _matching_brace(content: str, open_index: int) -> int | None:
    """Return the matching closing brace for an opening brace index."""
    depth = 0
    for index in range(open_index, len(content)):
        if content[index] == "{":
            depth += 1
        elif content[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def repair_kotlin_plugin_resolution(project_root: Path) -> None:
    """Fix the legacy/wrong Kotlin plugin ID in the extracted build workspace.

    Kotlin's Gradle plugin is published under `org.jetbrains.kotlin.android`.
    Ensure the settings plugin-management repositories can resolve it, without
    changing plugin versions, AGP, wrapper, Java, or application configuration.
    """
    excluded = {"build", ".gradle", ".idea", "node_modules"}
    build_files = [
        path for path in project_root.rglob("build.gradle*")
        if not any(part in excluded for part in path.relative_to(project_root).parts)
    ]
    wrong_id = "com.jetbrains.kotlin.android"
    official_id = "org.jetbrains.kotlin.android"
    changed_files: list[Path] = []
    kotlin_plugin_found = False

    for path in build_files:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if wrong_id in content:
            content = content.replace(wrong_id, official_id)
            path.write_text(content, encoding="utf-8")
            changed_files.append(path)
            print(f"AndroidForge: replaced {wrong_id} with {official_id} in {path}", flush=True)
        if official_id in content or wrong_id in content:
            kotlin_plugin_found = True
        declarations = re.findall(
            r"\bid\s*\(?\s*['\"]org\.jetbrains\.kotlin\.android['\"]",
            content,
        )
        if len(declarations) > 1:
            print(
                f"WARNING: multiple Kotlin Android plugin declarations in {path}; "
                "review plugins blocks for duplicate/conflicting declarations.",
                flush=True,
            )

    # Do not make unrelated projects' settings files noisier.
    if not kotlin_plugin_found:
        return

    settings_files = [
        project_root / "settings.gradle.kts",
        project_root / "settings.gradle",
        project_root / "android" / "settings.gradle.kts",
        project_root / "android" / "settings.gradle",
    ]
    for settings in settings_files:
        if not settings.is_file():
            continue
        content = settings.read_text(encoding="utf-8", errors="replace")
        plugin_match = re.search(r"\bpluginManagement\s*\{", content)
        required = ("google", "mavenCentral", "gradlePluginPortal")

        if not plugin_match:
            block = (
                "pluginManagement {\n"
                "    repositories {\n"
                "        google()\n"
                "        mavenCentral()\n"
                "        gradlePluginPortal()\n"
                "    }\n"
                "}\n\n"
            )
            content = block + content
            settings.write_text(content, encoding="utf-8")
            print(f"AndroidForge: added pluginManagement repositories to {settings}", flush=True)
            continue

        plugin_open = content.find("{", plugin_match.start())
        plugin_close = _matching_brace(content, plugin_open)
        if plugin_close is None:
            print(f"WARNING: could not parse pluginManagement block in {settings}", flush=True)
            continue
        plugin_body = content[plugin_open + 1:plugin_close]
        repositories_match = re.search(r"\brepositories\s*\{", plugin_body)
        missing = [
            repo for repo in required
            if not re.search(rf"\b{repo}\s*\(\s*\)", plugin_body)
        ]
        if not missing:
            continue

        if repositories_match:
            repos_open = plugin_open + 1 + plugin_body.find("{", repositories_match.start())
            repos_close = _matching_brace(content, repos_open)
            if repos_close is None or repos_close > plugin_close:
                print(f"WARNING: could not parse plugin repositories in {settings}", flush=True)
                continue
            indent = "        "
            additions = "".join(f"\n{indent}{repo}()" for repo in missing) + "\n"
            content = content[:repos_close] + additions + content[repos_close:]
        else:
            additions = (
                "\n    repositories {\n"
                + "".join(f"        {repo}()\n" for repo in missing)
                + "    }\n"
            )
            content = content[:plugin_close] + additions + content[plugin_close:]
        settings.write_text(content, encoding="utf-8")
        print(
            f"AndroidForge: added plugin repositories ({', '.join(missing)}) to {settings}",
            flush=True,
        )


def run(cmd: list[str], cwd: Path, log_file: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run a command, stream stdout/stderr to console AND a log file."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    print(f"\n=== Running: {' '.join(cmd)}", flush=True)
    print(f"    cwd: {cwd}", flush=True)
    print(f"    log: {log_file}", flush=True)
    start = time.time()
    full_env = os.environ.copy()
    if env:
        full_env.update(env)

    with log_file.open("w", encoding="utf-8", errors="replace") as f:
        f.write(f"$ {' '.join(cmd)}\n")
        f.write(f"# cwd: {cwd}\n\n")
        f.flush()
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=full_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            f.write(line)
        rc = proc.wait()
    elapsed = time.time() - start
    print(f"=== Exit {rc} after {elapsed:.1f}s", flush=True)
    return rc, str(log_file)


def maybe_regenerate_wrapper(project_root: Path, gradle_version: str | None, log_dir: Path) -> bool:
    """If gradle-wrapper.jar is missing, run `gradle wrapper` to regenerate."""
    jar = project_root / "gradle" / "wrapper" / "gradle-wrapper.jar"
    if jar.exists():
        return True
    if not gradle_version:
        print("WARNING: cannot regenerate wrapper — no Gradle version specified", flush=True)
        return False
    cmd = ["gradle", "wrapper", "--gradle-version", gradle_version, "--distribution-type", "bin"]
    rc, _ = run(cmd, project_root, log_dir / "regenerate-wrapper.log")
    return rc == 0 and jar.exists()


def main() -> int:
    parser = argparse.ArgumentParser(description="AndroidForge build project")
    parser.add_argument("--root", required=True, help="Project root path")
    parser.add_argument("--detect", required=True, help="Detection JSON (string or path)")
    parser.add_argument("--toolchain", required=True, help="Toolchain JSON (string or path)")
    parser.add_argument("--variant", default="auto", choices=["auto", "debug", "release", "bundle"])
    parser.add_argument("--log-dir", default=None, help="Directory to write logs")
    parser.add_argument("--output", default=None, help="Write JSON summary to this file")
    args = parser.parse_args()

    def load(s: str) -> Any:
        if Path(s).exists():
            return json.loads(Path(s).read_text())
        return json.loads(s)

    detect = load(args.detect)
    toolchain = load(args.toolchain)

    root = Path(args.root).resolve()
    log_dir = Path(args.log_dir) if args.log_dir else root.parent / "androidforge-logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    # The workflow extracts the uploaded source ZIP before invoking this script.
    # Repair that actual workspace (not a temporary copy) before Gradle starts.
    repair_kotlin_plugin_resolution(root)

    project_type = detect.get("project_type", "unknown")
    needs_gradle = toolchain.get("needs_gradle", False)
    needs_flutter = toolchain.get("needs_flutter", False)
    use_wrapper = toolchain.get("use_wrapper", False)

    # Filter build commands based on requested variant
    all_commands = toolchain.get("build_commands", [])
    prep_commands = toolchain.get("prep_commands", []) or []
    if args.variant != "auto":
        filtered = []
        for cmd in all_commands:
            cmd_str = " ".join(cmd).lower()
            if args.variant == "debug" and "debug" in cmd_str:
                filtered.append(cmd)
            elif args.variant == "release" and "release" in cmd_str:
                filtered.append(cmd)
            elif args.variant == "bundle" and "bundle" in cmd_str:
                filtered.append(cmd)
        if filtered:
            all_commands = filtered

    # If we use gradlew, regenerate wrapper if missing
    if use_wrapper and project_type != "flutter":
        gradlew = root / "gradlew"
        if not gradlew.exists():
            print("WARNING: gradlew missing despite detection — regenerating via system gradle", flush=True)
            maybe_regenerate_wrapper(root, toolchain.get("gradle_version"), log_dir)

    build_env: dict[str, str] = {}
    if needs_flutter:
        # Flutter requires Java 17 for Android builds
        pass

    # Prep commands run first; failure is a warning, not a build failure.
    if prep_commands:
        print(f"\n=== Running {len(prep_commands)} prep command(s) — these do not count as build success ===", flush=True)
    for cmd in prep_commands:
        if use_wrapper and cmd and cmd[0].endswith("gradlew"):
            gradlew_path = Path(cmd[0])
            if gradlew_path.exists():
                try:
                    gradlew_path.chmod(gradlew_path.stat().st_mode | 0o111)
                except Exception:
                    pass
                cmd = ["/bin/sh", str(gradlew_path)] + cmd[1:]
        rc, _ = run(cmd, root, log_dir / f"prep-{int(time.time())}-{len(cmd)}.log", build_env)
        if rc != 0:
            print(f"⚠ prep command failed (rc={rc}): {' '.join(cmd)}", flush=True)
        else:
            print(f"✓ prep command ok: {' '.join(cmd)}", flush=True)

    # Run build commands, stopping at first success.
    success = False
    last_rc = 1
    last_log: str = ""
    successful_command: list[str] | None = None

    for cmd in all_commands:
        if use_wrapper and cmd and cmd[0].endswith("gradlew"):
            gradlew_path = Path(cmd[0])
            if gradlew_path.exists():
                try:
                    gradlew_path.chmod(gradlew_path.stat().st_mode | 0o111)
                except Exception:
                    pass
                cmd = ["/bin/sh", str(gradlew_path)] + cmd[1:]
        rc, log = run(cmd, root, log_dir / f"build-{int(time.time())}-{len(cmd)}.log", build_env)
        last_rc = rc
        last_log = log
        if rc == 0:
            success = True
            successful_command = cmd
            break

    result = {
        "project_root": str(root),
        "project_type": project_type,
        "build_succeeded": success,
        "successful_command": successful_command,
        "exit_code": last_rc,
        "log_file": last_log,
        "prep_commands_run": prep_commands,
        "build_commands_attempted": all_commands,
    }
    output = json.dumps(result, indent=2)
    if args.output:
        Path(args.output).write_text(output)
    else:
        print(output)

    gh_output = os.environ.get("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as f:
            f.write(f"build_succeeded={'true' if success else 'false'}\n")
            f.write(f"exit_code={last_rc}\n")
            f.write(f"log_file={last_log}\n")
            if successful_command:
                f.write(f"successful_command={' '.join(successful_command)}\n")
            f.write(f"json<<EOF\n{json.dumps(result)}\nEOF\n")

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
