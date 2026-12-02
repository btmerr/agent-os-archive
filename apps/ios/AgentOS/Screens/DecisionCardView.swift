import SwiftUI

/// Native review card for a decision that needs the owner's attention.
/// Field order mirrors the web card (agentos/web/app.js renderDecisions):
/// promises · touches · bounds · execution role · verified by · spent.
struct DecisionCardView: View {
    let decision: Decision
    var highlighted = false
    /// Owner actions stay ahead of implementation evidence on every native
    /// surface; exact scope remains available in a standard disclosure.
    var actionFirst = false
    /// WorkView supplies the navigation push; the card stays portable.
    var onOpenMission: ((String) -> Void)?
    /// Product review sheets dismiss after a recorded answer; embedded
    /// operator cards keep their inline acknowledgement by leaving this nil.
    var onAnswered: (() -> Void)?

    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    @State private var oracleOpen = false
    @State private var evidenceOpen = false
    @State private var detailOpen = false
    @Environment(\.dynamicTypeSize) private var typeSize
    @State private var infoLine: String?
    @State private var failure: String?
    @State private var confirmChoice: String?
    @State private var overridePrompt: OverridePrompt?
    @State private var overrideReason = ""
    /// The risk packet read beside this card; a failed read says so
    /// instead of leaving the rows silently absent.
    @State private var packet: DecisionPacket?
    @State private var packetFailed = false

    private struct OverridePrompt {
        var choice: String
        var detail: String
    }

    var body: some View {
        CardView(needsYou: true) {
            VStack(alignment: .leading, spacing: 0) {
                header
                    .gridPad(cols: 2, rows: 0.5)
                HairlineDivider()
                if let question = decision.question, !question.isEmpty {
                    Text(question)
                        .font(.headline)
                        .foregroundStyle(DS.ink)
                        .lineSpacing(3)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .gridPad(cols: 2, rows: 0.5)
                }
                if actionFirst {
                    packetSection
                    ignoredLine
                    admissionPreview
                    responseFeedback
                    HairlineDivider()
                    actionsRow
                        .gridPad(cols: 2, rows: 0.5)
                    if decision.evidencePack != nil ||
                        decision.whyNow?.isEmpty == false {
                        evidenceDisclosure
                    }
                    if decision.hasDetail { detailDisclosure }
                } else {
                    evidenceBody
                    if decision.hasDetail { detailDisclosure }
                    packetSection
                    admissionPreview
                    ignoredLine
                    responseFeedback
                    HairlineDivider()
                    actionsRow
                        .gridPad(cols: 2, rows: 0.5)
                }
            }
        }
        // Deep-link arrival outline: instant on, removed with a 150ms
        // ease-out fade (web parity). Amber is legal here — needs-you.
        .overlay {
            RoundedRectangle(cornerRadius: 16)
                .strokeBorder(DS.amber.opacity(0.45), lineWidth: 1)
                .opacity(highlighted ? 1 : 0)
                .allowsHitTesting(false)
        }
        .animation(reduceMotion || highlighted ? nil : .easeOut(duration: 0.15),
                   value: highlighted)
        .contentShape(Rectangle())
        .onTapGesture {
            openMissionOrDecisionDetail()
        }
        .task(id: decision.id) { await loadPacket() }
    }

    // MARK: Header

    @ViewBuilder
    private var header: some View {
        Group {
            if typeSize >= .accessibility1 {
                // Stacked at accessibility sizes: the chip never truncates
                // and the title keeps full width (review F9).
                VStack(alignment: .leading, spacing: 0) {
                    StatusToken(state: stateStyle("DECISION"))
                    Text(decision.title ?? decision.decisionId)
                        .font(DSType.question.font)
                        .foregroundStyle(DS.ink)
                        .lineSpacing(grid.bodyLineSpacing)
                    if let riskMeta {
                        Text(riskMeta)
                            .font(.callout)
                            .foregroundStyle(DS.inkDim)
                    }
                }
            } else {
                HStack(alignment: .firstTextBaseline, spacing: grid.cell) {
                    StatusToken(state: stateStyle("DECISION"))
                    Text(decision.title ?? decision.decisionId)
                        .font(DSType.question.font)
                        .foregroundStyle(DS.ink)
                        .lineLimit(2)
                        .lineSpacing(grid.bodyLineSpacing)
                    Spacer(minLength: 0)
                    // Risk is useful review context; the internal graph ID is
                    // available to assistive technology without competing.
                    if let riskMeta {
                        Text(riskMeta)
                            .font(.caption)
                            .foregroundStyle(DS.inkDim)
                    }
                }
            }
        }
        .accessibilityValue(Text("Decision ID \(decision.decisionId)"))
    }

    private var riskMeta: String? {
        guard let tier = decision.evidencePack?.riskTier ?? decision.riskTier
                ?? packet?.risk?.tier,
              !tier.isEmpty else { return nil }
        return "\(tier.capitalized) risk"
    }

    // MARK: Pack field table (ORDER FROZEN — mirrors app.js)

    @ViewBuilder
    private var evidenceBody: some View {
        if let pack = decision.evidencePack {
            packTable(pack)
                .gridPad(cols: 2, rows: 0.5)
            if let why = decision.whyNow, !why.isEmpty {
                oracleDisclosure(why)
            }
        } else if let why = decision.whyNow, !why.isEmpty {
            // Web parity: no pack → the reasoning shows plainly.
            Text(why)
                .font(DSType.narrative.font)
                .foregroundStyle(DS.inkDim)
                .lineSpacing(3)
                .frame(maxWidth: .infinity, alignment: .leading)
                .gridPad(cols: 2, rows: 0.5)
        }
    }

    private var evidenceDisclosure: some View {
        DisclosureGroup(isExpanded: $evidenceOpen) {
            if evidenceOpen {
                evidenceBody
                    .padding(.top, 6)
            }
        } label: {
            VStack(alignment: .leading, spacing: 2) {
                Text("Exact specification")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(DS.ink)
                Text("Scope, safeguards, engines, and verification")
                    .font(.caption)
                    .foregroundStyle(DS.inkDim)
            }
        }
        .tint(DS.inkDim)
        .gridPad(cols: 2, rows: 0.5)
    }

    private func packTable(_ pack: EvidencePack) -> some View {
        VStack(alignment: .leading, spacing: grid.row / 2) {
            if let promises = pack.expectedOutcome, !promises.isEmpty {
                PackTextRow(label: "promises", text: promises, mono: false)
            }
            PackRow(label: "touches") {
                VStack(alignment: .leading, spacing: 0) {
                    Text(touchesLine(pack.blastRadius))
                        .font(grid.body)
                        .foregroundStyle(DS.ink)
                        .lineSpacing(grid.bodyLineSpacing)
                    Text("in \(Format.repoName(pack.blastRadius?.repository))")
                        .font(grid.dense)
                        .foregroundStyle(DS.inkDim)
                }
            }
            PackTextRow(label: "bounds", text: boundsLine(pack.blastRadius))
            if let mix = pack.engineMix {
                PackTextRow(label: "engines", text: mix.line)
            }
            if let role = pack.executionRole {
                PackRow(label: "execution role") {
                    VStack(alignment: .leading, spacing: 0) {
                        Text(roleLine(role))
                            .font(grid.body)
                            .foregroundStyle(DS.ink)
                            .lineSpacing(grid.bodyLineSpacing)
                        if let short = Format.digestShort(role.digest) {
                            Text(short)
                                .font(grid.dense)
                                .foregroundStyle(DS.inkDim)
                        }
                    }
                }
            }
            let commands = pack.verificationCommandLines
            if let requirements = pack.proofRequirements, !requirements.isEmpty {
                PackRow(label: "proof required") {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(requirements) { proof in
                            VStack(alignment: .leading, spacing: 4) {
                                Text("\(proof.number). \(proof.criterion)")
                                    .font(.headline)
                                Text("\(proof.label). \(proof.instruction)")
                                    .foregroundStyle(DS.inkDim)
                            }
                        }
                    }
                }
            }
            if !commands.isEmpty {
                PackRow(label: "verified by") {
                    VStack(alignment: .leading, spacing: 0) {
                        ForEach(Array(commands.enumerated()), id: \.offset) { _, line in
                            Text(line)
                                .font(grid.body)
                                .foregroundStyle(DS.ink)
                                .lineSpacing(grid.bodyLineSpacing)
                        }
                    }
                }
            }
            if let spent = decision.costSoFar?.spentLine {
                PackTextRow(label: "spent", text: spent)
            }
        }
    }

    /// Web behavior: missing paths render "?" — the only ghost allowed.
    private func touchesLine(_ blast: BlastRadius?) -> String {
        let paths = blast?.writablePaths ?? []
        return paths.isEmpty ? "?" : paths.joined(separator: "\n")
    }

    private func boundsLine(_ blast: BlastRadius?) -> String {
        let engine = blast?.engine ?? "?"
        let files = blast?.maxFiles.map(String.init) ?? "?"
        let lines = blast?.maxDiffLines.map(String.init) ?? "?"
        let network = blast?.network == true ? "on" : "off"
        return "\(engine) · ≤\(files) files · ≤\(lines) lines · network \(network)"
    }

    /// "implementer v1" — label repeated as id is noise (review F3).
    private func roleLine(_ role: ExecutionRole) -> String {
        let id = role.id ?? role.label ?? "?"
        let version = role.version ?? "?"
        if let label = role.label,
           label.caseInsensitiveCompare(id) != .orderedSame {
            return "\(label) · \(id) v\(version)"
        }
        return "\(id) v\(version)"
    }

    // MARK: Decision packet (expiry · lane · risk flags · evidence)

    @ViewBuilder
    private var packetSection: some View {
        if let packet {
            VStack(alignment: .leading, spacing: grid.row / 2) {
                PackTextRow(label: "Expires", text: expiryLine(packet.expiry),
                            color: packet.expiry?.answerable == true ? DS.ink : DS.red,
                            mono: false)
                PackTextRow(label: "Lane", text: laneLine(packet.rule), mono: false)
                PackRow(label: "Risk flags") {
                    riskFlagList(packet.riskFlags ?? [])
                }
                PackTextRow(label: "Evidence",
                            text: evidenceLine(packet.evidence?.specReadiness),
                            mono: false)
            }
            .gridPad(cols: 2, rows: 0.5)
        } else if packetFailed {
            Text("Packet unavailable")
                .font(.callout)
                .foregroundStyle(DS.inkDim)
                .frame(maxWidth: .infinity, alignment: .leading)
                .gridPad(cols: 2, rows: 0.5)
        }
    }

    private func riskFlagList(_ flags: [PacketRiskFlag]) -> some View {
        VStack(alignment: .leading, spacing: grid.row / 4) {
            if flags.isEmpty {
                Text("None")
                    .font(DSType.narrative.font)
                    .foregroundStyle(DS.inkDim)
            }
            ForEach(flags, id: \.self) { flag in
                VStack(alignment: .leading, spacing: 0) {
                    Text([spoken(flag.flag), flag.path ?? ""]
                        .filter { !$0.isEmpty }.joined(separator: " · "))
                        .font(grid.body)
                        .foregroundStyle(DS.ink)
                        .lineSpacing(grid.bodyLineSpacing)
                    if let why = flag.why, !why.isEmpty {
                        Text(why)
                            .font(grid.dense)
                            .foregroundStyle(DS.inkDim)
                    }
                }
            }
        }
    }

    /// The server decides answerability; the card only states it.
    private func expiryLine(_ expiry: PacketExpiry?) -> String {
        let when = Format.dateTime(expiry?.expiresAt) ?? expiry?.expiresAt
            ?? "No recorded expiry"
        return expiry?.answerable == true
            ? "\(when) · can still be answered"
            : "\(when) · can no longer be answered"
    }

    private func laneLine(_ rule: PacketRule?) -> String {
        let lane = "\(spoken(rule?.lane ?? "unrecorded")) lane"
        let matched = rule?.guardedPathsMatched ?? []
        return matched.isEmpty ? lane
            : "\(lane) · matches \(matched.joined(separator: ", "))"
    }

    private func evidenceLine(_ readiness: SpecReadiness?) -> String {
        let line = "Spec readiness: \(readiness?.summary ?? "Unrecorded")"
        guard readiness?.ready == false,
              let reply = readiness?.correctiveReply, !reply.isEmpty
        else { return line }
        return "\(line)\n\(reply)"
    }

    /// "credential_path" → "Credential path".
    private func spoken(_ value: String?) -> String {
        let words = (value ?? "").replacingOccurrences(of: "_", with: " ")
        return words.prefix(1).uppercased() + words.dropFirst()
    }

    private func loadPacket() async {
        guard let client = store.settings.makeClient() else {
            packetFailed = true
            return
        }
        do {
            let value: DecisionPacket = try await client.get(
                "decisions/\(decision.decisionId)/packet")
            packet = value
            packetFailed = false
        } catch {
            packet = nil
            packetFailed = true
        }
    }

    // MARK: Oracle's reasoning (collapsed by default)

    private func oracleDisclosure(_ why: String) -> some View {
        DisclosureGroup(isExpanded: $oracleOpen) {
            if oracleOpen {
                Text(why)
                    .font(.body)
                    .foregroundStyle(DS.ink)
                    .lineSpacing(3)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.top, 6)
            }
        } label: {
            Text("Why now")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(DS.ink)
        }
        .tint(DS.inkDim)
        .gridPad(cols: 2, rows: 0.5)
    }

    // MARK: What this card means (ORDER FROZEN — mirrors app.js decisionDetail)
    // goal · pull request · conflicts · gate · diagnostic · per-option effects.

    private var detailDisclosure: some View {
        DisclosureGroup(isExpanded: $detailOpen) {
            if detailOpen {
                VStack(alignment: .leading, spacing: grid.row / 2) {
                    if let rationale = decision.rationale, !rationale.isEmpty {
                        PackTextRow(label: "Why", text: rationale, mono: false)
                    }
                    if decision.missionRef != nil || decision.missionGoal?.isEmpty == false {
                        PackRow(label: "goal") {
                            if let reference = decision.missionRef {
                            NodeReferenceChip(reference: reference) { ref in
                                if ref.type == "Mission" { onOpenMission?(ref.id) }
                            }
                            } else {
                                Text(decision.missionGoal ?? "")
                                    .font(grid.body).foregroundStyle(DS.ink)
                            }
                        }
                    }
                    if let url = decision.prUrl, !url.isEmpty {
                        PackRow(label: "pull request") {
                            prLink(url)
                        }
                    }
                    let conflicts = decision.conflicts ?? []
                    if !conflicts.isEmpty {
                        PackRow(label: "conflicts") {
                            VStack(alignment: .leading, spacing: 0) {
                                ForEach(Array(conflicts.enumerated()), id: \.offset) { _, path in
                                    Text(path)
                                        .font(grid.body)
                                        .foregroundStyle(DS.ink)
                                        .lineSpacing(grid.bodyLineSpacing)
                                }
                            }
                        }
                    } else if let command = decision.gateCommand, !command.isEmpty {
                        PackTextRow(label: "gate", text: command)
                    }
                    if conflicts.isEmpty, let diagnostic = decision.diagnostic,
                       !diagnostic.isEmpty {
                        PackTextRow(label: "diagnostic", text: diagnostic)
                    }
                    let effects = decision.optionEffects ?? [:]
                    ForEach(decision.options ?? [], id: \.self) { option in
                        if let effect = effects[option] {
                            PackTextRow(
                                label: option.replacingOccurrences(of: "_", with: " "),
                                text: effect)
                        }
                    }
                }
                .padding(.top, 8)
            }
        } label: {
            Text("Decision details")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(DS.ink)
        }
        .tint(DS.inkDim)
        .gridPad(cols: 2, rows: 0.5)
    }

    @ViewBuilder
    private func prLink(_ url: String) -> some View {
        let label = decision.prNumber.map { "#\($0)" } ?? url
        if let target = URL(string: url) {
            Link(destination: target) {
                VStack(alignment: .leading, spacing: 0) {
                    Text(label)
                        .font(grid.body)
                        .foregroundStyle(DS.ink)
                        .underline()
                        .lineSpacing(grid.bodyLineSpacing)
                    Text(url)
                        .font(grid.dense)
                        .foregroundStyle(DS.inkDim)
                }
            }
            .buttonStyle(.plain)
        } else {
            Text(url)
                .font(grid.body)
                .foregroundStyle(DS.ink)
                .lineSpacing(grid.bodyLineSpacing)
        }
    }

    private var ignoredLine: some View {
        VStack(alignment: .leading, spacing: 4) {
            if let consequence = decision.consequenceIfIgnored,
               !consequence.isEmpty {
                if typeSize.isAccessibilitySize {
                    Text(consequence)
                } else {
                    Label {
                        Text(consequence)
                    } icon: {
                        Image(systemName: "pause.circle")
                    }
                }
            }
            if let defaultOption = decision.defaultOption,
               !defaultOption.isEmpty, defaultOption != "none" {
                Text("If you do nothing, Agent OS will \(displayTitle(for: defaultOption).lowercased()).")
            } else {
                Text("No option is selected automatically.")
            }
        }
        .font(.callout)
        .foregroundStyle(DS.inkDim)
        .lineSpacing(2)
        .frame(maxWidth: .infinity, alignment: .leading)
        .gridPad(cols: 2, rows: 0.5)
    }

    @ViewBuilder
    private var admissionPreview: some View {
        if let admission = decision.admission {
            PackRow(label: "admission") {
                if admission.status == "immediate" {
                    Text("Starts immediately").font(DSType.narrative.font).foregroundStyle(DS.green)
                } else {
                    HStack(spacing: grid.cell) {
                        Text("Queues behind").font(DSType.narrative.font).foregroundStyle(DS.ink)
                        if let holder = admission.holderRef {
                            NodeReferenceChip(reference: holder) { ref in
                                if ref.type == "Mission" { onOpenMission?(ref.id) }
                            }
                        } else { Text("queued work").font(grid.body) }
                        Text("(position \(admission.position ?? 0))").font(grid.body)
                    }
                }
            }
            .gridPad(cols: 2, rows: 0.5)
        }
    }

    // MARK: Actions

    @ViewBuilder
    private var responseFeedback: some View {
        if let infoLine {
            Text(infoLine)
                .font(grid.dense)
                .foregroundStyle(DS.inkDim)
                .frame(maxWidth: .infinity, alignment: .leading)
                .gridPad(cols: 2, rows: 0.5)
        }
        if let failure {
            ErrorBanner(message: failure)
                .gridPad(cols: 2, rows: 0.5)
        }
        if let prompt = overridePrompt {
            VStack(alignment: .leading, spacing: grid.row / 2) {
                Text(prompt.detail).font(grid.dense).foregroundStyle(DS.red)
                TextField("One-line override reason", text: $overrideReason)
                    .textFieldStyle(.roundedBorder)
                HStack {
                    Button("Cancel") { overridePrompt = nil; overrideReason = "" }
                    Button("Override and Approve") {
                        submit(prompt.choice, override: true)
                    }
                    .disabled(
                        overrideReason.isEmpty || overrideReason.count > 240 ||
                        overrideReason.trimmingCharacters(in: .whitespaces) !=
                            overrideReason)
                }
            }
            .gridPad(cols: 2, rows: 0.5)
        }
    }

    private func openMissionOrDecisionDetail() {
        guard let reference = decision.missionRef,
              reference.type == "Mission" else {
            detailOpen = true
            return
        }
        Task {
            await store.refreshMission(reference.id)
            if store.mission(reference.id) != nil {
                onOpenMission?(reference.id)
            } else {
                detailOpen = true
            }
        }
    }

    private var actionsRow: some View {
        let busy = store.pending.contains(decision.id)
        return ViewThatFits(in: .horizontal) {
            HStack(spacing: 2 * grid.cell) {
                actionButtons(busy: busy)
            }
            .fixedSize(horizontal: true, vertical: false)
            VStack(alignment: .leading, spacing: grid.row / 2) {
                actionButtons(busy: busy)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .confirmationDialog(
            "Confirm",
            isPresented: Binding(get: { confirmChoice != nil },
                                 set: { if !$0 { confirmChoice = nil } }),
            titleVisibility: .visible,
            presenting: confirmChoice
        ) { choice in
            Button(displayTitle(for: choice),
                   role: .destructive) {
                submit(choice)
            }
            Button("Cancel", role: .cancel) {}
        } message: { choice in
            Text("This will \(displayTitle(for: choice).lowercased()).")
        }
    }

    @ViewBuilder
    private func actionButtons(busy: Bool) -> some View {
        ForEach(decision.options ?? [], id: \.self) { option in
            VStack(alignment: .leading, spacing: 6) {
                ActionButton(title: displayTitle(for: option),
                             verb: verb(for: option),
                             busy: busy) {
                    if verb(for: option) == .destructive {
                        confirmChoice = option
                    } else {
                        submit(option)
                    }
                }
                if let effect = decision.optionEffects?[option], !effect.isEmpty {
                    Text(effect)
                        .font(.footnote)
                        .foregroundStyle(DS.inkDim)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityLabel("Effect: \(effect)")
                }
            }
        }
    }

    private func displayTitle(for option: String) -> String {
        if let label = decision.optionLabels?[option], !label.isEmpty {
            return label
        }
        return switch option.lowercased() {
        case "approve": "Approve"
        case "revise": "Request changes"
        case "discard": "Discard Build"
        case "resume": "Resume once"
        case "defer": "Keep paused"
        default:
            option.replacingOccurrences(of: "_", with: " ").capitalized
        }
    }

    private func verb(for option: String) -> ActionButton.Verb {
        let o = option.lowercased()
        if o.contains("approve") || o.contains("authorize")
            || o.contains("allow") || o.contains("accept")
            || o.contains("resume") { return .commit }
        if o.contains("reject") || o.contains("deny")
            || o.contains("discard") || o.contains("decline") { return .destructive }
        return .neutral
    }

    private func submit(_ choice: String, override: Bool = false) {
        infoLine = nil
        failure = nil
        Task {
            let outcome = await store.answerDecision(
                decision.id, choice: choice, overridePreflight: override,
                preflightOverrideReason: override ? overrideReason : nil)
            switch outcome {
            case .ok:
                infoLine = override
                    ? "Override recorded. Approval accepted."
                    : "Decision accepted."
                overridePrompt = nil
                overrideReason = ""
                onAnswered?()
            case .info(let message):
                infoLine = message
            case .needsOverride(let detail):
                overridePrompt = OverridePrompt(choice: choice, detail: detail)
            case .failed(let message):
                failure = message
            }
        }
    }
}
