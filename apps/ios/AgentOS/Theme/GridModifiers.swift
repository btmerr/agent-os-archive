import SwiftUI

/// Grid-quantized spacing. House rule: no raw numeric padding or
/// spacing outside Theme/ — everything routes through these.
private struct GridPad: ViewModifier {
    @Environment(\.grid) private var grid
    let cols: CGFloat
    let rows: CGFloat

    func body(content: Content) -> some View {
        content
            .padding(.horizontal, cols * grid.cell)
            .padding(.vertical, rows * grid.row)
    }
}

private struct RowFrame: ViewModifier {
    @Environment(\.grid) private var grid
    let rows: CGFloat
    let alignment: Alignment

    func body(content: Content) -> some View {
        content.frame(height: rows * grid.row, alignment: alignment)
    }
}

extension View {
    func gridPad(cols: CGFloat = 0, rows: CGFloat = 0) -> some View {
        modifier(GridPad(cols: cols, rows: rows))
    }

    /// Pin a single-line element to an exact number of rows.
    func rowFrame(_ rows: CGFloat = 1, alignment: Alignment = .leading) -> some View {
        modifier(RowFrame(rows: rows, alignment: alignment))
    }
}

/// 1pt rule in the line token — the only divider in the system
/// (box-drawing is structural, shadows do not exist).
struct HairlineDivider: View {
    var body: some View {
        Rectangle().fill(DS.line).frame(height: 1)
    }
}
