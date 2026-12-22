#!/usr/bin/env bash
# Rebuild ../ui_dump_dex.mjs from UiDump.java (#3279). Needs a JDK 17 and curl; run it e.g. in
#   docker run --rm -v "$PWD:/w" -w /w gradle:8.10.2-jdk17 bash scripts/phone-search/ui-dump/build.sh
# The Android classes it names are compile-time stubs; the phone supplies the real ones.
set -euo pipefail
cd "$(dirname "$0")"
R8_VERSION=8.9.35
R8_SHA256=204b2fc2b0f4e888dc0ef748b58090def1bf4185068d36abbb94841dbc7107a8
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
curl -fsSL -o "$tmp/r8.jar" "https://dl.google.com/android/maven2/com/android/tools/r8/$R8_VERSION/r8-$R8_VERSION.jar"
echo "$R8_SHA256  $tmp/r8.jar" | sha256sum -c - >&2
mkdir -p "$tmp/src/android/app" "$tmp/src/android/graphics" "$tmp/src/android/view/accessibility" "$tmp/stub" "$tmp/out" "$tmp/dex"
cat > "$tmp/src/android/app/UiAutomation.java" <<'J'
package android.app;
public class UiAutomation { public android.view.accessibility.AccessibilityNodeInfo getRootInActiveWindow() { return null; } }
J
cat > "$tmp/src/android/graphics/Rect.java" <<'J'
package android.graphics;
public final class Rect { public int left, top, right, bottom; }
J
cat > "$tmp/src/android/view/accessibility/AccessibilityNodeInfo.java" <<'J'
package android.view.accessibility;
public class AccessibilityNodeInfo {
  public void getBoundsInScreen(android.graphics.Rect r) {}
  public CharSequence getText() { return null; }
  public String getViewIdResourceName() { return null; }
  public CharSequence getClassName() { return null; }
  public CharSequence getPackageName() { return null; }
  public int getChildCount() { return 0; }
  public AccessibilityNodeInfo getChild(int i) { return null; }
  public boolean isVisibleToUser() { return false; }
}
J
javac --release 11 -d "$tmp/stub" "$tmp"/src/android/app/*.java "$tmp"/src/android/graphics/*.java "$tmp"/src/android/view/accessibility/*.java
javac --release 11 -g:none -cp "$tmp/stub" -d "$tmp/out" UiDump.java
java -cp "$tmp/r8.jar" com.android.tools.r8.D8 --release --min-api 34 --classpath "$tmp/stub" --output "$tmp/dex" "$tmp/out/UiDump.class" >&2
{
  echo "// Built from ui-dump/UiDump.java by ui-dump/build.sh (#3279) — do not edit by hand."
  echo "export const UI_DUMP_SOURCE_SHA256 = \"$(sha256sum UiDump.java | cut -d' ' -f1)\";"
  echo "export const UI_DUMP_SHA256 = \"$(sha256sum "$tmp/dex/classes.dex" | cut -d' ' -f1)\";"
  echo "export const UI_DUMP_DEX = \"$(base64 -w0 "$tmp/dex/classes.dex")\";"
} > ../ui_dump_dex.mjs
