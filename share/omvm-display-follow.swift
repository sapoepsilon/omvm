// SPDX-License-Identifier: GPL-2.0-or-later
import CoreGraphics
import Foundation

var pending = false
let stateFile = NSString(string: "~/Library/omvm/display-follow.state").expandingTildeInPath

func loadState() -> [String: String] {
    (NSDictionary(contentsOfFile: stateFile) as? [String: String]) ?? [:]
}
func saveState(_ s: [String: String]) {
    (s as NSDictionary).write(toFile: stateFile, atomically: true)
}
var lastNative = loadState()

func defaultMode(_ d: CGDirectDisplayID, _ native: CGDisplayMode) -> CGDisplayMode {
    let kDisplayModeDefaultFlag: UInt32 = 0x0000_0004
    let opts = [kCGDisplayShowDuplicateLowResolutionModes: true] as CFDictionary
    let modes = (CGDisplayCopyAllDisplayModes(d, opts) as? [CGDisplayMode]) ?? []
    return modes.first { $0.ioFlags & kDisplayModeDefaultFlag != 0 && $0.isUsableForDesktopGUI() } ?? native
}

func nativeMode(_ d: CGDirectDisplayID) -> CGDisplayMode? {
    let modes = (CGDisplayCopyAllDisplayModes(d, nil) as? [CGDisplayMode]) ?? []
    return modes.filter { $0.pixelWidth == $0.width && $0.isUsableForDesktopGUI() }
        .max { $0.width * $0.height < $1.width * $1.height }
}

func follow() {
    pending = false
    var count: UInt32 = 0
    var ids = [CGDirectDisplayID](repeating: 0, count: 16)
    guard CGGetOnlineDisplayList(16, &ids, &count) == .success else { return }
    for d in ids.prefix(Int(count)) {
        guard let native = nativeMode(d) else { continue }
        let size = "\(native.width)x\(native.height)", key = String(d)
        if lastNative[key] == size { continue }
        lastNative[key] = size
        saveState(lastNative)
        let want = defaultMode(d, native)
        guard let cur = CGDisplayCopyDisplayMode(d),
              cur.width != want.width || cur.height != want.height ||
              cur.pixelWidth != want.pixelWidth else { continue }
        var cfg: CGDisplayConfigRef?
        guard CGBeginDisplayConfiguration(&cfg) == .success else { continue }
        CGConfigureDisplayWithDisplayMode(cfg, d, want, nil)
        let err = CGCompleteDisplayConfiguration(cfg, .permanently)
        print("display \(d): \(cur.width)x\(cur.height)/\(cur.pixelWidth)px -> \(want.width)x\(want.height)/\(want.pixelWidth)px (default): \(err.rawValue)")
        fflush(stdout)
    }
}

CGDisplayRegisterReconfigurationCallback({ _, flags, _ in
    if flags.contains(.beginConfigurationFlag) || pending { return }
    pending = true
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { follow() }
}, nil)
setvbuf(stdout, nil, _IOLBF, 0)
follow()
CFRunLoopRun()
