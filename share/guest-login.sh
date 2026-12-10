# SPDX-License-Identifier: GPL-2.0-or-later
omvm_guest_login() {
    set -euo pipefail
    local user="${LOGIN_USER:?}" kc="${KCPASSWORD_B64:?}" ver build sa k
    id -u "$user" >/dev/null || { echo "no account $user in the guest" >&2; exit 1; }

    printf '%s' "$kc" | base64 -D | sudo -n tee /etc/kcpassword >/dev/null
    sudo -n chown root:wheel /etc/kcpassword
    sudo -n chmod 600 /etc/kcpassword
    sudo -n defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser -string "$user"

    ver="$(sw_vers -productVersion)"
    build="$(sw_vers -buildVersion)"
    sa=com.apple.SetupAssistant
    for k in DidSeeAccessibility DidSeeActivationLock DidSeeAppStore DidSeeAppearanceSetup \
        DidSeeApplePaySetup DidSeeAvatarSetup DidSeeCloudDiagnostics DidSeeCloudSetup \
        DidSeeIntelligence DidSeeLockdownMode DidSeePrivacy DidSeeScreenTime DidSeeSiriSetup \
        DidSeeSoftwareUpdate DidSeeSyncSetup DidSeeSyncSetup2 DidSeeTermsOfAddress \
        DidSeeTouchIDSetup DidSeeTrueTonePrivacy DidSeeUpdateCompleted DidSeeWallpaper \
        DidSeeiCloudLoginForStorageServices SkipFirstLoginOptimization; do
        defaults write "$sa" "$k" -bool true
    done
    for k in LastSeenCloudProductVersion LastSeenSiriProductVersion LastSeenBuddyProductVersion \
        LastSeenDiagnosticsProductVersion LastSeenSoftwareUpdateProductVersion \
        LastPreLoginTasksPerformedVersion; do
        defaults write "$sa" "$k" -string "$ver"
    done
    for k in LastSeenBuddyBuildVersion LastPreLoginTasksPerformedBuild; do
        defaults write "$sa" "$k" -string "$build"
    done
    defaults write "$sa" LastPrivacyBundleVersion -string 2

    local skip="Accessibility Appearance AppleID AppStore Biometric DeviceToDeviceMigration
        Diagnostics EnableLockdownMode FileVault iCloudDiagnostics iCloudStorage Intelligence
        Location LockdownMode Payment Privacy Restore ScreenSaver ScreenTime Siri SoftwareUpdate
        TermsOfAddress TOS TouchIDSetup UpdateCompleted Wallpaper Welcome"
    local mp="/Library/Managed Preferences" f
    sudo -n mkdir -p "$mp/$user"
    for f in "$mp/$sa.managed" "$mp/$user/$sa.managed"; do
        # shellcheck disable=SC2086  # one array element per word
        sudo -n defaults write "$f" SkipSetupItems -array $skip
        sudo -n defaults write "$f" SkipCloudSetup -bool true
        sudo -n defaults write "$f" SkipSiriSetup -bool true
        sudo -n defaults write "$f" SkipPrivacySetup -bool true
        if sudo -n test -e "$f.plist"; then sudo -n chmod 644 "$f.plist"; fi
    done

    for k in AutomaticallyInstallMacOSUpdates AutomaticDownload; do
        sudo -n defaults write /Library/Preferences/com.apple.SoftwareUpdate "$k" -bool false
    done

    echo "automatic login: $user (Setup Assistant panes for macOS $ver $build marked seen)"
}
omvm_guest_login < /dev/null
