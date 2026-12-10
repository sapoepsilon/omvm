#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
main() {
    set -euo pipefail
    sudo -n defaults write /Library/Preferences/.GlobalPreferences METAL_ERROR_MODE -int 5
    sudo -n chmod 644 /Library/Preferences/.GlobalPreferences.plist
    defaults write com.apple.Accessibility EnhancedBackgroundContrastEnabled -bool true
    defaults write com.apple.Accessibility ReduceMotionEnabled -bool true
    defaults write com.apple.Accessibility DarkenSystemColors -bool true
    defaults write -g AppleInterfaceStyle Dark
    defaults write com.apple.WindowManager StandardHideWidgets -bool true
    defaults write com.apple.WindowManager StageManagerHideWidgets -bool true
    defaults write com.apple.WindowManager EnableStandardClickToShowDesktop -bool false
    defaults write com.apple.dock magnification -bool false
    defaults write com.apple.dock launchanim -bool false
    defaults write com.apple.dock mineffect -string scale
    defaults write -g NSAutomaticWindowAnimationsEnabled -bool false
    defaults write -g NSWindowResizeTime -float 0.001
    python3 - <<'PY'
import os, plistlib
p = os.path.expanduser("~/Library/Application Support/com.apple.wallpaper/Store/Index.plist")
url = "file:///System/Library/Desktop%20Pictures/Solid%20Colors/Black.png"
choice = {"Configuration": plistlib.dumps({"type": "imageFile", "url": {"relative": url}}, fmt=plistlib.FMT_BINARY),
          "Files": [{"relative": url}], "Provider": "com.apple.wallpaper.choice.image"}
import datetime
now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None, microsecond=0)
linked = {"Type": "linked", "Linked": {"Content": {"Choices": [choice], "EncodedOptionValues": "$null", "Shuffle": "$null"},
                                       "LastSet": now, "LastUse": now}}
d = plistlib.load(open(p, "rb")) if os.path.exists(p) else {"Displays": {}, "Spaces": {}}
for k in ("AllSpacesAndDisplays", "SystemDefault"):
    d[k] = linked
os.makedirs(os.path.dirname(p), exist_ok=True)
plistlib.dump(d, open(p, "wb"), fmt=plistlib.FMT_BINARY)
PY
    echo "+ omvm 71-reduce-effects: METAL_ERROR_MODE=5, reduce transparency/motion, contrast, dark, no widgets, solid wallpaper" |
        sudo -n tee -a /etc/vmapple-image-version >/dev/null
    echo "layer 71-reduce-effects complete"
}
main "$@" < /dev/null
