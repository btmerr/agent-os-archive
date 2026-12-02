import SwiftUI
import UIKit

/// The character grid — law, not vibe (DESIGN_SYSTEM.md): horizontal
/// quantum = one mono cell, vertical quantum = the row (20pt at 13pt
/// body). Every padding, margin, and line pitch is a multiple of the
/// quantum. Built once per Dynamic Type scale at the app root and
/// injected through the environment; the whole grid scales uniformly,
/// so the ratio system survives accessibility sizes.
nonisolated struct DSGrid: Equatable {
    let cell: CGFloat
    let row: CGFloat
    let bodySize: CGFloat
    let denseSize: CGFloat
    /// Extra spacing between wrapped lines so the interline pitch is
    /// exactly one row (SwiftUI has no CSS line-height).
    let bodyLineSpacing: CGFloat

    init(bodyPt: CGFloat = DS.bodyPt, displayScale: CGFloat = 2) {
        let factor = bodyPt / DS.bodyPt
        let font = AppFont.ui(size: bodyPt)
        let scale = max(displayScale, 1)
        let rawRow = DS.rowPt * factor
        bodySize = bodyPt
        denseSize = (DS.densePt * factor).rounded()
        cell = ("0" as NSString).size(withAttributes: [.font: font]).width
        row = (rawRow * scale).rounded() / scale
        bodyLineSpacing = max(0, row - (font.lineHeight + font.leading))
    }

    var body: Font { AppFont.swiftUI(size: bodySize) }
    var bodyBold: Font { AppFont.swiftUI(size: bodySize, bold: true) }
    var dense: Font { AppFont.swiftUI(size: denseSize) }
    var denseBold: Font { AppFont.swiftUI(size: denseSize, bold: true) }
}

extension EnvironmentValues {
    @Entry var grid = DSGrid()
}
