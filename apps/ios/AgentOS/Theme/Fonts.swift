import SwiftUI
import UIKit

/// Commit Mono resolution with the design system's sanctioned fallback
/// stack (ui-monospace / SF Mono). One family only — hierarchy comes
/// from size + weight + dim ink, never a second face.
/// PostScript names recorded by tools/fetch_commit_mono.py.
nonisolated enum AppFont {
    static let regularName = "CommitMonoV142-400Regular"
    static let boldName = "CommitMonoV142-700Regular"

    /// True when Commit Mono failed to load and SF Mono is standing in —
    /// surfaced as a dim banner in Settings so proof shots stay honest.
    static let isFallback: Bool = UIFont(name: regularName, size: DS.bodyPt) == nil

    static func ui(size: CGFloat, bold: Bool = false) -> UIFont {
        if let font = UIFont(name: bold ? boldName : regularName, size: size) {
            return font
        }
        return .monospacedSystemFont(ofSize: size, weight: bold ? .bold : .regular)
    }

    /// The grid owns Dynamic Type scaling (a scaled size is passed in),
    /// so the font itself is fixed-size on purpose.
    static func swiftUI(size: CGFloat, bold: Bool = false) -> Font {
        isFallback
            ? .system(size: size, weight: bold ? .bold : .regular, design: .monospaced)
            : .custom(bold ? boldName : regularName, fixedSize: size)
    }
}
