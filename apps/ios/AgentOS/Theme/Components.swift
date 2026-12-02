import SwiftUI

// MARK: - Product shape constants (concentric-ish, iOS 18-safe)

private enum R {
    static let card: CGFloat = 16
    static let control: CGFloat = 11
    static let pill: CGFloat = 8
}

// MARK: - State vocabulary

/// One state → token + SF Symbol + color. State is never color-only: the
/// system symbol keeps it readable colorblind and in grayscale.
nonisolated struct StateStyle: Equatable {
    let token: String
    let symbolName: String
    let colorRole: ColorRole

    nonisolated enum ColorRole: Equatable {
        case amber, green, red, dim
    }

    var color: Color {
        switch colorRole {
        case .amber: DS.amber
        case .green: DS.green
        case .red: DS.red
        case .dim: DS.inkDim
        }
    }

}

/// The complete frozen vocabulary. `merged` overlays MERGED over any
/// display state (mission detail carries the flag). Unknown states
/// render dim with a question-mark symbol — never crash, never blank,
/// never amber.
nonisolated func stateStyle(_ raw: String?, merged: Bool = false) -> StateStyle {
    if merged {
        return StateStyle(token: "Merged", symbolName: "checkmark.circle.fill", colorRole: .green)
    }
    switch (raw ?? "").uppercased() {
    case "DECISION": return StateStyle(token: "Decision", symbolName: "exclamationmark.circle.fill", colorRole: .amber)
    case "APPROVAL": return StateStyle(token: "Approval", symbolName: "exclamationmark.circle.fill", colorRole: .amber)
    case "SPEC_READY": return StateStyle(token: "Spec ready", symbolName: "exclamationmark.circle.fill", colorRole: .amber)
    case "WAITING": return StateStyle(token: "Waiting", symbolName: "clock.fill", colorRole: .amber)
    case "DRAFT": return StateStyle(token: "Draft", symbolName: "circle", colorRole: .dim)
    case "APPROVED": return StateStyle(token: "Approved", symbolName: "checkmark.circle", colorRole: .dim)
    case "QUEUED": return StateStyle(token: "Queued", symbolName: "clock", colorRole: .dim)
    case "PLANNING": return StateStyle(token: "Planning", symbolName: "ellipsis.circle.fill", colorRole: .green)
    case "RUNNING": return StateStyle(token: "Running", symbolName: "play.circle.fill", colorRole: .green)
    case "VERIFYING": return StateStyle(token: "Verifying", symbolName: "checkmark.circle", colorRole: .green)
    case "REVIEWING": return StateStyle(token: "Reviewing", symbolName: "eye.circle.fill", colorRole: .green)
    case "DRAFT_READY": return StateStyle(token: "Draft ready", symbolName: "checkmark.circle.fill", colorRole: .green)
    case "MERGED": return StateStyle(token: "Merged", symbolName: "checkmark.circle.fill", colorRole: .green)
    case "SUPERSEDED": return StateStyle(token: "Superseded", symbolName: "minus.circle.fill", colorRole: .dim)
    case "DONE": return StateStyle(token: "Done", symbolName: "checkmark.circle.fill", colorRole: .green)
    case "FAILED", "ERROR": return StateStyle(token: "Failed", symbolName: "xmark.circle.fill", colorRole: .red)
    case "RECOVERY_REQUIRED": return StateStyle(token: "Recovery", symbolName: "arrow.clockwise.circle.fill", colorRole: .red)
    case "CANCELLED": return StateStyle(token: "Cancelled", symbolName: "minus.circle.fill", colorRole: .dim)
    case "":
        return StateStyle(token: "Unknown", symbolName: "questionmark.circle", colorRole: .dim)
    case let other:
        let token = other.replacingOccurrences(of: "_", with: " ").capitalized
        return StateStyle(token: String(token.prefix(14)), symbolName: "questionmark.circle", colorRole: .dim)
    }
}

extension StateStyle {
    /// The same state, presented as last-known rather than current: the
    /// token keeps its name, the symbol and tint say "not confirmed now".
    var asStale: StateStyle {
        StateStyle(token: token, symbolName: "clock.badge.questionmark", colorRole: .dim)
    }
}

/// Retained for callers that still reference it; the product chip is
/// natural-width, so this is only a legacy alignment hint.
let stateTokenWidth = 11

// MARK: - Status token (soft tinted pill; symbol carries state without color)

struct StatusToken: View {
    enum Style { case chip, column }

    let state: StateStyle
    var style: Style = .chip

    var body: some View {
        Group {
            switch style {
            case .chip:
                HStack(spacing: 5) {
                    Image(systemName: state.symbolName)
                        .font(.caption2.weight(.semibold))
                        .accessibilityHidden(true)
                    Text(state.token)
                        .font(.caption.weight(.semibold))
                        .fixedSize()
                }
                .foregroundStyle(state.color)
                .padding(.horizontal, 9)
                .padding(.vertical, 4)
                .background(state.color.opacity(0.14), in: RoundedRectangle(cornerRadius: R.pill))
                .accessibilityLabel(accessibilityText)
            case .column:
                HStack(spacing: 5) {
                    Image(systemName: state.symbolName)
                        .font(.caption2.weight(.semibold))
                        .accessibilityHidden(true)
                    Text(state.token).font(.caption.weight(.medium))
                }
                .foregroundStyle(state.color)
                .accessibilityLabel(accessibilityText)
            }
        }
        // Badges are supporting labels, not reading content. They still grow,
        // but cap before they overpower the title and action they qualify.
        .dynamicTypeSize(...DynamicTypeSize.accessibility1)
    }

    private var accessibilityText: String {
        switch state.colorRole {
        case .amber: "\(state.token), needs you"
        case .green: "\(state.token), active"
        case .red: "\(state.token), failed"
        case .dim: state.token
        }
    }
}

/// SF Symbol + token, for field-table headers.
struct StateGlyphText: View {
    let state: StateStyle

    var body: some View {
        HStack(spacing: 5) {
            Image(systemName: state.symbolName)
                .font(.caption2.weight(.semibold))
                .accessibilityHidden(true)
            Text(state.token).font(.caption.weight(.semibold))
        }
        .foregroundStyle(state.color)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(state.token)
    }
}

/// One typed graph identity everywhere: readable label, native button
/// semantics, and a stable deep-link destination.
struct NodeReferenceChip: View {
    let reference: NodeReference
    var onOpen: ((NodeReference) -> Void)?

    var body: some View {
        Group {
            if let onOpen {
                Button { onOpen(reference) } label: { label }
                    .buttonStyle(.plain)
            } else { label }
        }
        .accessibilityLabel("Open \(reference.type): \(reference.label)")
    }

    private var label: some View {
        Text(reference.label)
            .font(DSType.narrative.font)
            .foregroundStyle(DS.green)
            .multilineTextAlignment(.leading)
    }
}

// MARK: - Field row (SF label rail · caller-fonted value)

/// `Label` above/beside a value. The label is quiet SF; the value's
/// voice is the caller's choice (mono for machine data, SF for prose).
struct PackRow<Value: View>: View {
    let label: String
    @ViewBuilder var value: Value
    @Environment(\.dynamicTypeSize) private var typeSize
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass

    var body: some View {
        if horizontalSizeClass == .compact || typeSize >= .accessibility1 {
            VStack(alignment: .leading, spacing: 3) {
                labelText
                value
            }
        } else {
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                labelText.frame(width: 92, alignment: .leading)
                value
                Spacer(minLength: 0)
            }
        }
    }

    private var labelText: some View {
        Text(label.uppercased())
            .font(.caption2.weight(.semibold))
            .tracking(0.5)
            .foregroundStyle(DS.inkDim)
    }
}

/// Convenience text row. `mono` (default true) picks the machine voice;
/// pass `mono: false` for human prose.
struct PackTextRow: View {
    let label: String
    let text: String
    var color: Color = DS.ink
    var mono: Bool = true

    var body: some View {
        PackRow(label: label) {
            Text(text)
                .font(mono ? DSType.command.font : DSType.narrative.font)
                .foregroundStyle(color)
                .lineSpacing(3)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

// MARK: - Card (soft elevated surface; amber rail = needs-you)

struct CardView<Content: View>: View {
    var needsYou = false
    @ViewBuilder var content: Content

    var body: some View {
        content
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(DS.surface, in: RoundedRectangle(cornerRadius: R.card))
            .overlay(
                RoundedRectangle(cornerRadius: R.card)
                    .strokeBorder(DS.line.opacity(0.6), lineWidth: 1)
            )
            .overlay(alignment: .leading) {
                if needsYou {
                    RoundedRectangle(cornerRadius: 2)
                        .fill(DS.amber)
                        .frame(width: 3)
                        .padding(.vertical, 14)
                        .padding(.leading, 1)
                }
            }
    }
}

// MARK: - Action button (product verbs; SF; 44pt target)

/// commit = filled (deliberate); destructive = red tint (confirm
/// upstream); neutral = quiet. Tint carries the consequence.
struct ActionButton: View {
    enum Verb { case commit, destructive, neutral }

    let title: String
    var verb: Verb = .neutral
    var busy = false
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Text(busy ? "\(title)…" : title)
                .font(DSType.narrative.font.weight(.semibold))
                .foregroundStyle(foreground)
                .padding(.horizontal, 18)
                .frame(minHeight: 44)
                .background(background, in: RoundedRectangle(cornerRadius: R.control))
                .overlay(
                    RoundedRectangle(cornerRadius: R.control)
                        .strokeBorder(borderColor, lineWidth: 1)
                )
        }
        .buttonStyle(.plain)
        .disabled(busy)
        .opacity(busy ? 0.5 : 1)
        .contentShape(Rectangle())
    }

    private var foreground: Color {
        switch verb {
        case .commit: DS.bg
        case .destructive: DS.red
        case .neutral: DS.ink
        }
    }
    private var background: Color {
        switch verb {
        case .commit: DS.ink
        case .destructive: DS.red.opacity(0.12)
        case .neutral: DS.surface
        }
    }
    private var borderColor: Color {
        switch verb {
        case .commit: .clear
        case .destructive: DS.red.opacity(0.5)
        case .neutral: DS.line
        }
    }
}

// MARK: - Banners and empties

struct ErrorBanner: View {
    let message: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.caption)
            Text(message)
                .font(DSType.caption.font)
                .lineSpacing(2)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .foregroundStyle(DS.red)
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .background(DS.red.opacity(0.10), in: RoundedRectangle(cornerRadius: R.control))
    }
}

/// One quiet SF row. No illustration, no emoji, no ornament.
struct EmptyStateRow: View {
    let text: String

    var body: some View {
        Text(text)
            .font(DSType.narrative.font)
            .foregroundStyle(DS.inkDim)
            .padding(.horizontal, 16)
            .padding(.vertical, 18)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// Quiet SF section header (`Needs you`, `Missions`) with an optional
/// amber count. Uppercase + tracking reads as a label, not a shout.
struct SectionHeader: View {
    let title: String
    var amberCount: Int = 0
    @Environment(\.dynamicTypeSize) private var typeSize

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Text(title.uppercased())
                .font(.caption.weight(.semibold))
                .tracking(0.8)
                .foregroundStyle(DS.inkDim)
                .lineLimit(typeSize >= .accessibility1 ? nil : 1)
                .fixedSize(horizontal: false, vertical: true)
            if amberCount > 0 {
                Text("\(amberCount)")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.amber)
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 16)
        .padding(.top, 18)
        .padding(.bottom, 6)
        .dynamicTypeSize(...DynamicTypeSize.accessibility1)
    }
}
