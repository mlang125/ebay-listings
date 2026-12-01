import SwiftUI

// Reviewing drafts on the phone: the website's Drafts pages. A draft is edited here, its open questions
// answered (Claude rewrites it to match), its price estimate updated, and then it's published.

struct DraftBatchSummary: Codable, Identifiable, Hashable {
    var id: String { name }
    let name: String
    let tote: String?
    let total: Int
    let ready: Int
    let needsWork: Int
    let published: Int
    let skipped: Int?
    let open: Int
}
struct DraftBatchesReply: Codable { let batches: [DraftBatchSummary] }
struct DraftRow: Codable, Identifiable, Hashable {
    var id: String { sku }
    let sku: String
    let title: String?
    let price: Double?
    let quantity: Int?
    let state: String
    let problems: [String]
    let photo: String?
}
struct DraftBatchReply: Codable { let name: String; let tote: String?; let items: [DraftRow] }

struct Estimate: Codable, Hashable { let price: Double?; let range: [Double]?; let count: Int?; let confidence: String?; let checked: String? }
struct SoldSummary: Codable, Hashable { let count: Int?; let median: Double?; let low: Double?; let high: Double?; let checked: String? }
struct Comps: Codable, Hashable { let estimate: Estimate?; let sold: SoldSummary?; let soldUrl: String? }
/// A live eBay listing that eBay's image search found for the item's first photo.
struct EbayMatch: Codable, Hashable { let title: String?; let price: Double?; let condition: String?; let category: String?; let url: String? }
struct Package: Codable, Hashable { var weightOz: Double?; var lengthIn: Double?; var widthIn: Double?; var heightIn: Double? }
struct Answered: Codable, Hashable { let question: String; let answer: String; let at: String? }
struct PublishedListing: Codable, Hashable { let listingId: String? }
struct DraftData: Codable, Hashable {
    let title: String?
    let price: Double?
    let condition: String?
    let conditionDescription: String?
    let description: String?
    let categoryId: String?
    let category: String?
    let aspects: [String: [String]]?
    let needsCheck: [String]?
    let compQuery: String?
    let package: Package?
    let skip: String?
    let comps: Comps?
    let whiteboardNotes: String?
    let toteNote: String?
    let titleTrimmedFrom: String?
    let answers: [Answered]?
    let published: [String: PublishedListing]?
    let estimatedAspects: [String]?
    let ebayMatches: [EbayMatch]?
    let priceNote: String?
    let quantity: Int?  // identical units to list; missing means 1
}
struct ConditionChoice: Codable, Hashable { let value: String; let label: String }
struct DraftReply: Codable {
    let sku: String
    let batch: String
    let version: Int
    let state: String
    let problems: [String]
    let draft: DraftData
    let photos: [Photo]
    let conditions: [ConditionChoice]?
    let summary: String?
}
/// `refused`: drafts eBay turned down, with eBay's reason (each also says so among its problems until edited).
struct PublishReply: Codable {
    let messages: [String]
    let notReady: [String: [String]]
    let refused: [String: String]?
    /// Lines worth showing in red: drafts left out or refused.
    var failures: [String] { messages.filter { $0.contains(" not published: ") } + notReady.map { "\($0.key) not published: \($0.value.joined(separator: "; "))" } }
    var successes: [String] { messages.filter { !$0.contains(" not published: ") } }
}

let titleMax = 80

struct DeleteReply: Codable { struct Kept: Codable { let sku: String; let why: String }; let deleted: [String]; let kept: [Kept]; let batchDeleted: Bool }

func deletedMessage(_ r: DeleteReply, _ what: String) -> String {
    "Deleted \(r.deleted.count) item\(r.deleted.count == 1 ? "" : "s") from \(what)."
        + (r.kept.isEmpty ? "" : " Kept (already listed): " + r.kept.map(\.sku).joined(separator: ", ") + ".")
}

/// The one pending "are you sure?" for a screen. Rows only ask; the screen shows a single alert. (A dialog
/// on each row was dismissed as soon as the swipe closed and the row redrew.)
@MainActor
final class DeleteAsk: ObservableObject {
    struct Pending: Identifiable { let id = UUID(); let title: String; let message: String; let action: () -> Void }
    @Published var pending: Pending?
    func ask(_ title: String, _ message: String, _ action: @escaping () -> Void) { pending = Pending(title: title, message: message, action: action) }
}

/// Swipe either way to delete; the screen asks to confirm. Only for listers and admins (the server checks too).
struct SwipeToDelete: ViewModifier {
    @EnvironmentObject var session: Session
    @EnvironmentObject var asker: DeleteAsk
    let title: String
    let message: String
    let delete: () -> Void
    func body(content: Content) -> some View {
        if ["admin", "lister"].contains(session.user?.role ?? "") {
            content
                .swipeActions(edge: .trailing, allowsFullSwipe: false) { Button("Delete", role: .destructive) { asker.ask(title, message, delete) } }
                .swipeActions(edge: .leading, allowsFullSwipe: false) { Button("Delete", role: .destructive) { asker.ask(title, message, delete) } }
        } else {
            content
        }
    }
}

/// Put on a screen's list: the single confirmation its swipe-to-delete rows ask for.
struct ConfirmDeletes: ViewModifier {
    @ObservedObject var asker: DeleteAsk
    func body(content: Content) -> some View {
        content
            .environmentObject(asker)
            // SwiftUI clears this while it's redrawing; changing shared state then is what "Publishing changes
            // from within view updates" warns about, so the change waits for the redraw to finish.
            .alert(asker.pending?.title ?? "", isPresented: Binding(get: { asker.pending != nil },
                                                                    set: { shown in if !shown { DispatchQueue.main.async { asker.pending = nil } } }),
                   presenting: asker.pending) { p in
                Button("Delete", role: .destructive) { p.action() }
                Button("Cancel", role: .cancel) {}
            } message: { p in Text(p.message) }
    }
}

extension View {
    func confirmDeletes(_ asker: DeleteAsk) -> some View { modifier(ConfirmDeletes(asker: asker)) }
    func swipeToDelete(_ title: String, _ message: String, delete: @escaping () -> Void) -> some View {
        modifier(SwipeToDelete(title: title, message: message, delete: delete))
    }
}

func stateColor(_ state: String) -> Color {
    switch state {
    case "ready": return .green
    case "needs work": return .orange
    case "published": return .blue
    default: return .secondary
    }
}

/// The top of the Shoot tab: batches with drafts waiting for review.
struct DraftsSection: View {
    @EnvironmentObject var session: Session
    @State private var batches: [DraftBatchSummary] = []
    @State private var problem: String?
    @State private var done: String?
    let reloadKey: Int

    var waiting: [DraftBatchSummary] { batches.filter { $0.open > 0 } }

    var body: some View {
        Section {
            ProblemRow(text: problem)
            if waiting.isEmpty { Text("No drafts waiting.").foregroundStyle(.secondary) }
            if let done { Text(done).foregroundStyle(.green).font(.callout) }
            ForEach(waiting) { b in
                NavigationLink { DraftBatchView(name: b.name) } label: { DraftBatchLabel(batch: b) }
                    .swipeToDelete("Delete \(b.name)?", "Every item in it that was never listed is deleted, with its draft and photos. Published items stay. This can't be undone.") {
                        Task { await delete(b.name) }
                    }
            }
            NavigationLink("All drafted batches") { AllDraftBatches(batches: batches) }.font(.callout)
        } header: { Text("Drafts to review") }
        .task(id: reloadKey) { await load() }
    }

    func load() async { problem = await session.run { batches = try await API.shared.get("/drafts", as: DraftBatchesReply.self).batches } }

    func delete(_ name: String) async {
        problem = await session.run {
            let r: DeleteReply = try await API.shared.send("DELETE", "/drafts/batches/" + API.part(name))
            done = deletedMessage(r, name)
        }
        await load()
    }
}

struct DraftBatchLabel: View {
    let batch: DraftBatchSummary
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack { Text(batch.name).bold(); Spacer(); Text(batch.tote ?? "").font(.caption.bold()) }
            HStack(spacing: 10) {
                if batch.ready > 0 { Text("\(batch.ready) ready").foregroundStyle(.green) }
                if batch.needsWork > 0 { Text("\(batch.needsWork) need work").foregroundStyle(.orange) }
                if batch.published > 0 { Text("\(batch.published) published").foregroundStyle(.secondary) }
            }.font(.caption)
        }
    }
}

struct AllDraftBatches: View {
    let batches: [DraftBatchSummary]
    var body: some View {
        List(batches) { b in NavigationLink { DraftBatchView(name: b.name) } label: { DraftBatchLabel(batch: b) } }
            .navigationTitle("Drafted batches")
    }
}

/// One batch's drafts. Ready ones can be published together.
struct DraftBatchView: View {
    @EnvironmentObject var session: Session
    let name: String
    @State private var rows: [DraftRow] = []
    @State private var problem: String?
    @State private var messages: [String] = []
    @State private var confirm = false
    @State private var busy = false
    @StateObject private var asker = DeleteAsk()

    var ready: [DraftRow] { rows.filter { $0.state == "ready" } }
    var canPublish: Bool { ["admin", "lister"].contains(session.user?.role ?? "") }

    var body: some View {
        List {
            ProblemRow(text: problem)
            ForEach(messages, id: \.self) { m in
                Text(m).font(.callout).foregroundStyle(m.contains(" not published: ") ? .red : .primary)
            }
            ForEach(rows) { r in
                draftRow(r)
                    .swipeToDelete("Delete \(r.sku)?", "The item, its draft and its photos are deleted. This can't be undone.") {
                        Task { await deleteItem(r.sku) }
                    }
            }
        }
        .confirmDeletes(asker)
        .navigationTitle(name)
        .toolbar {
            if canPublish && !ready.isEmpty {
                Button(busy ? "Publishing…" : "Publish \(ready.count)") { confirm = true }.disabled(busy)
            }
        }
        .confirmationDialog("Publish \(ready.count) ready draft\(ready.count == 1 ? "" : "s") live on eBay?", isPresented: $confirm, titleVisibility: .visible) {
            Button("Publish \(ready.count)") { Task { await publish() } }
        }
        .refreshable { await load() }
        .task { await load() }
    }

    func deleteItem(_ sku: String) async {
        problem = await session.run {
            try await API.shared.sendNoReply("DELETE", "/drafts/" + API.part(sku))
            messages = ["Deleted \(sku)."]
        }
        await load()
    }

    func draftRow(_ r: DraftRow) -> some View {
        NavigationLink { DraftEditor(sku: r.sku) } label: {
            HStack(spacing: 10) {
                if let p = r.photo { AuthImage(path: p).frame(width: 56, height: 56).clipShape(RoundedRectangle(cornerRadius: 6)) }
                VStack(alignment: .leading, spacing: 2) {
                    HStack {
                        Text(r.sku).font(.caption.monospaced())
                        Text(r.state).font(.caption).foregroundStyle(stateColor(r.state))
                        Spacer()
                        if let p = r.price { Text(money(p)).font(.caption) }
                        if let q = r.quantity, q > 1 { Text("×\(q)").font(.caption).foregroundStyle(.secondary) }
                    }
                    Text(r.title ?? "(not drafted yet)").lineLimit(2)
                    if r.state == "needs work", let first = r.problems.first {
                        Text(r.problems.count > 1 ? "\(first) (+\(r.problems.count - 1) more)" : first)
                            .font(.caption).foregroundStyle(.orange).lineLimit(1)
                    }
                }
            }
        }
    }

    func load() async {
        do {
            rows = try await API.shared.get("/drafts/batches/" + API.part(name), as: DraftBatchReply.self).items
            problem = nil
        } catch let e as APIError where e.status == 404 {
            rows = []  // its last item was deleted
            problem = nil
        } catch {
            problem = await session.run { throw error }
        }
    }

    func publish() async {
        busy = true
        defer { busy = false }
        let failed = await session.run {
            let r: PublishReply = try await API.shared.send("POST", "/drafts/publish", ["skus": ready.map(\.sku)])
            messages = r.failures + r.successes
        }
        await load()
        if let failed { problem = failed }  // load() clears problems; this one has to stay on screen
    }
}

/// One item specific being edited: a name and its values ("a | b").
struct AspectRow: Identifiable, Hashable { let id = UUID(); var name: String; var values: String }

/// Review and correct one draft, answer its questions, update its price estimate, publish it.
struct DraftEditor: View {
    @EnvironmentObject var session: Session
    let sku: String
    @State private var loaded: DraftReply?
    @State private var title = ""
    @State private var price = ""
    @State private var quantity = "1"
    @State private var condition = ""
    @State private var conditionNotes = ""
    @State private var description = ""
    @State private var categoryId = ""
    @State private var aspects: [AspectRow] = []
    @State private var questions: [String] = []
    @State private var answers: [String: String] = [:]
    @State private var compQuery = ""
    @State private var package = Package()
    @State private var skip = ""
    @State private var problem: String?
    @State private var done: String?
    @State private var busy = false
    @State private var conflict: DraftReply?
    @State private var confirmPublish = false
    @State private var viewing: Int?

    var canResolve: Bool { ["admin", "lister"].contains(session.user?.role ?? "") }
    var published: Bool { loaded?.state == "published" }
    var listingId: String? { loaded?.draft.published?.values.compactMap(\.listingId).first }

    var body: some View {
        Form {
            ProblemRow(text: problem)
            if let done { Text(done).foregroundStyle(.green).font(.callout) }
            if let d = loaded {
                photos(d)
                header(d)
                if !questions.isEmpty && !published { questionsSection }
                Group {
                Section {
                    HStack {
                        TextField("Title", text: $title, axis: .vertical)
                        Text("\(title.count)/\(titleMax)").font(.caption.monospacedDigit())
                            .foregroundStyle(title.count > titleMax ? .red : .secondary)
                    }
                    if let cut = d.draft.titleTrimmedFrom { Text("Cut to \(titleMax) characters from: \(cut)").font(.caption).foregroundStyle(.secondary) }
                    TextField("Price", text: $price).keyboardType(.decimalPad)
                    LabeledContent("Quantity") {
                        TextField("1", text: $quantity).keyboardType(.numberPad).multilineTextAlignment(.trailing)
                    }
                    Picker("Condition", selection: $condition) {
                        ForEach(conditionChoices(d), id: \.value) { Text($0.label).tag($0.value) }
                    }
                } header: { Text("Listing") }
                if let note = d.draft.priceNote, !note.isEmpty { Section { Text("Price: \(note)").font(.callout) } }
                compsSection(d)
                if let m = d.draft.ebayMatches, !m.isEmpty { matchesSection(m) }
                Section("Condition notes") { TextField("Wear, flaws, what's missing", text: $conditionNotes, axis: .vertical).lineLimit(2...6) }
                Section("Description") { TextField("Description", text: $description, axis: .vertical).lineLimit(5...20) }
                Section {
                    TextField("Category ID", text: $categoryId).keyboardType(.numberPad)
                    if let c = d.draft.category { Text(c).font(.caption).foregroundStyle(.secondary) }
                } header: { Text("Category") }
                aspectsSection
                Section("Package") {
                    number("Weight (oz)", \.weightOz)
                    number("Length (in)", \.lengthIn)
                    number("Width (in)", \.widthIn)
                    number("Height (in)", \.heightIn)
                }
                Section {
                    TextField("Leave empty to list it", text: $skip)
                } header: { Text("Don't list (reason)") }
                }
                .disabled(published)
                if !published {
                    Section {
                        Button(busy ? "Saving…" : "Save") { Task { await save() } }.disabled(busy || !dirty)
                        if canResolve {
                            Button("Save and publish") { confirmPublish = true }.disabled(busy)
                        }
                    }
                }
            }
        }
        .navigationTitle(sku)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar { if !published && loaded != nil { Button("Save") { Task { await save() } }.disabled(busy || !dirty) } }
        .task { await load() }
        .confirmationDialog("Save and publish \(sku) live on eBay?", isPresented: $confirmPublish, titleVisibility: .visible) {
            Button("Publish") { Task { await saveAndPublish() } }
        }
        .alert("Someone else saved this draft", isPresented: Binding(get: { conflict != nil }, set: { if !$0 { conflict = nil } })) {
            Button("Keep mine") { if let c = conflict { loaded = c; conflict = nil; Task { await save() } } }
            Button("Load theirs", role: .cancel) { if let c = conflict { fill(c) }; conflict = nil }
        } message: { Text("They saved it while you were editing, so your changes weren't saved yet.") }
        .sheet(item: Binding(get: { viewing.map { PhotoIndex(index: $0) } }, set: { viewing = $0?.index })) { start in
            PhotoViewer(photos: loaded?.photos ?? [], start: start.index)
        }
    }

    @ViewBuilder func photos(_ d: DraftReply) -> some View {
        if !d.photos.isEmpty {
            Section {
                ScrollView(.horizontal) {
                    HStack {
                        ForEach(Array(d.photos.enumerated()), id: \.offset) { n, p in
                            AuthImage(path: p.url).frame(width: 110, height: 110).clipShape(RoundedRectangle(cornerRadius: 8))
                                .onTapGesture { viewing = n }
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder func header(_ d: DraftReply) -> some View {
        Section {
            HStack { Text(d.state).bold().foregroundStyle(stateColor(d.state)); Spacer(); Text(d.batch).font(.caption) }
            if published {
                if let id = listingId, let url = URL(string: "https://www.ebay.com/itm/\(id)") {
                    Link("Published as listing \(id). Change it on eBay from now on.", destination: url)
                }
            }
            if let w = d.draft.whiteboardNotes, !w.isEmpty { LabeledContent("Note", value: w).font(.callout) }
            if let t = d.draft.toteNote, !t.isEmpty { LabeledContent("Tote note", value: t).font(.callout) }
            ForEach(d.problems, id: \.self) { Text($0).foregroundStyle(.orange).font(.callout) }
            if let e = d.draft.estimatedAspects, !e.isEmpty {
                Text("Estimated from the photos (check if it matters): \(e.joined(separator: ", "))").font(.caption).foregroundStyle(.secondary)
            }
            if let a = d.draft.answers, !a.isEmpty {
                DisclosureGroup("Answered questions (\(a.count))") {
                    ForEach(a, id: \.self) { Text("\($0.question) **\($0.answer)**").font(.callout) }
                }
            }
        }
    }

    var questionsSection: some View {
        Section {
            ForEach(questions, id: \.self) { q in
                VStack(alignment: .leading) {
                    HStack(alignment: .top) {
                        Text(q).font(.callout)
                        Spacer()
                        Button("Skip") { Task { await skip([q]) } }.buttonStyle(.bordered).disabled(busy || dirty)
                    }
                    TextField("Answer", text: Binding(get: { answers[q, default: ""] }, set: { answers[q] = $0 }))
                        .textFieldStyle(.roundedBorder)
                }
            }
            if canResolve {
                Button("Apply answers (about \(money(0.05)))") { Task { await applyAnswers() } }
                    .disabled(busy || dirty || answers.values.allSatisfy { $0.trimmingCharacters(in: .whitespaces).isEmpty })
            }
            if questions.count > 1 {
                Button("Skip all") { Task { await skip(questions) } }.disabled(busy || dirty)
            }
        } header: { Text("Claude's questions (optional)") } footer: {
            Text(dirty ? "Save your edits first." :
                    "You can publish without answering. Answers go to Claude, which rewrites the draft to match. Skipping is free, and a skipped question is never asked again.")
        }
    }

    func matchesSection(_ matches: [EbayMatch]) -> some View {
        Section {
            DisclosureGroup("Found on eBay from the first photo (\(matches.count))") {
                ForEach(matches, id: \.self) { m in
                    VStack(alignment: .leading, spacing: 2) {
                        if let u = m.url.flatMap(URL.init(string:)) { Link(m.title ?? "Listing", destination: u).font(.callout) }
                        else { Text(m.title ?? "").font(.callout) }
                        Text([money(m.price), m.condition ?? "", m.category ?? ""].filter { !$0.isEmpty }.joined(separator: " · "))
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
        } footer: { Text("Live listings that look like this item: what Claude used for the brand, words and price (asking prices, not sales).") }
    }

    func skip(_ chosen: [String]) async {
        guard let version = loaded?.version else { return }
        busy = true
        defer { busy = false }
        problem = await session.run {
            fill(try await API.shared.send("POST", "/drafts/\(API.part(sku))/skip", ["version": version, "questions": chosen], as: DraftReply.self))
            done = chosen.count == 1 ? "Skipped." : "Skipped \(chosen.count) questions."
        }
    }

    @ViewBuilder func compsSection(_ d: DraftReply) -> some View {
        Section {
            if let e = d.draft.comps?.estimate, let p = e.price, (e.count ?? 0) > 0 {
                Text("Estimate **\(money(p))**" + (e.range.map { $0.count == 2 ? " (\(money($0[0]))–\(money($0[1])))" : "" } ?? "")
                     + ", \(e.count ?? 0) similar, \(e.confidence ?? "?") confidence, \(e.checked ?? "")").font(.callout)
            } else if let e = d.draft.comps?.estimate {
                Text("No similar listings found (\(e.checked ?? "")). Try shorter search words.").font(.callout)
            } else {
                Text("No price estimate yet.").font(.callout).foregroundStyle(.secondary)
            }
            if let s = d.draft.comps?.sold, let m = s.median {
                Text("Sold: \(s.count ?? 0), median \(money(m)) (\(money(s.low))–\(money(s.high)))").font(.callout)
            }
            TextField("Search words for comps", text: $compQuery)
            Button("Update estimate") { Task { await updateEstimate() } }.disabled(busy || dirty || published)
            if let u = d.draft.comps?.soldUrl, let url = URL(string: u) { Link("Sold listings on eBay", destination: url) }
        } header: { Text("Price check") } footer: { if dirty { Text("Save first: the estimate uses the saved search words.") } }
    }

    var aspectsSection: some View {
        Section {
            ForEach($aspects) { $a in
                HStack {
                    TextField("Name", text: $a.name).frame(maxWidth: 120).font(.callout.bold())
                    TextField("Values (a | b)", text: $a.values)
                }
            }
            .onDelete { aspects.remove(atOffsets: $0) }
            Button("Add item specific") { aspects.append(AspectRow(name: "", values: "")) }
        } header: { Text("Item specifics") }
    }

    func number(_ label: String, _ key: WritableKeyPath<Package, Double?>) -> some View {
        LabeledContent(label) {
            TextField("", text: Binding(
                get: { package[keyPath: key].map { $0.formatted(.number.precision(.fractionLength(0...2))) } ?? "" },
                set: { package[keyPath: key] = Double($0) }
            )).keyboardType(.decimalPad).multilineTextAlignment(.trailing)
        }
    }

    func conditionChoices(_ d: DraftReply) -> [ConditionChoice] {
        var c = d.conditions ?? []
        if !condition.isEmpty && !c.contains(where: { $0.value == condition }) { c.append(ConditionChoice(value: condition, label: condition)) }
        return c
    }

    // MARK: - state

    func fill(_ d: DraftReply) {
        loaded = d
        title = d.draft.title ?? ""
        price = d.draft.price.map { String(format: "%.2f", $0) } ?? ""
        quantity = String(d.draft.quantity ?? 1)
        condition = d.draft.condition ?? ""
        conditionNotes = d.draft.conditionDescription ?? ""
        description = d.draft.description ?? ""
        categoryId = d.draft.categoryId ?? ""
        aspects = (d.draft.aspects ?? [:]).sorted { $0.key < $1.key }.map { AspectRow(name: $0.key, values: $0.value.joined(separator: " | ")) }
        questions = d.draft.needsCheck ?? []
        answers = [:]
        compQuery = d.draft.compQuery ?? ""
        package = d.draft.package ?? Package()
        skip = d.draft.skip ?? ""
    }

    var editedAspects: [String: [String]] {
        var out: [String: [String]] = [:]
        for a in aspects {
            let name = a.name.trimmingCharacters(in: .whitespaces)
            let values = a.values.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
            if !name.isEmpty && !values.isEmpty { out[name] = values }
        }
        return out
    }

    /// Only the fields that differ from what was loaded, so a save never touches the rest.
    var changes: [String: Any] {
        guard let d = loaded?.draft else { return [:] }
        var c: [String: Any] = [:]
        if title.trimmingCharacters(in: .whitespaces) != (d.title ?? "") { c["title"] = title.trimmingCharacters(in: .whitespaces) }
        let p = Double(price.replacingOccurrences(of: "$", with: "").trimmingCharacters(in: .whitespaces))
        if p != d.price { c["price"] = p.map { $0 as Any } ?? price }
        let q = quantity.trimmingCharacters(in: .whitespaces)
        if q != String(d.quantity ?? 1) { c["quantity"] = Int(q).map { $0 as Any } ?? q }  // the server explains a bad one
        if condition != (d.condition ?? "") { c["condition"] = condition }
        if conditionNotes != (d.conditionDescription ?? "") { c["condition_description"] = conditionNotes }
        if description != (d.description ?? "") { c["description"] = description }
        if categoryId != (d.categoryId ?? "") { c["category_id"] = categoryId }
        if editedAspects != (d.aspects ?? [:]) { c["aspects"] = editedAspects }
        if questions != (d.needsCheck ?? []) { c["needs_check"] = questions }
        if compQuery != (d.compQuery ?? "") { c["comp_query"] = compQuery }
        if package != (d.package ?? Package()) {
            var pk: [String: Any] = [:]
            if let v = package.weightOz { pk["weight_oz"] = v }
            if let v = package.lengthIn { pk["length_in"] = v }
            if let v = package.widthIn { pk["width_in"] = v }
            if let v = package.heightIn { pk["height_in"] = v }
            c["package"] = pk
        }
        if skip.trimmingCharacters(in: .whitespaces) != (d.skip ?? "") { c["skip"] = skip.isEmpty ? NSNull() : skip as Any }
        return c
    }
    var dirty: Bool { !changes.isEmpty }

    // MARK: - server

    func load() async {
        problem = await session.run { fill(try await API.shared.get("/drafts/" + API.part(sku), as: DraftReply.self)) }
    }

    @discardableResult
    func save() async -> Bool {
        guard let version = loaded?.version, dirty else { return true }
        busy = true
        defer { busy = false }
        var body = changes
        body["version"] = version
        do {
            fill(try await API.shared.send("PATCH", "/drafts/" + API.part(sku), body, as: DraftReply.self))
            done = "Saved."
            problem = nil
            return true
        } catch let e as APIError where e.code == "conflict" {
            // Their version comes back with the 409; keep the person's edits on screen and ask.
            if let data = try? await API.shared.request("GET", "/drafts/" + API.part(sku)),
               let theirs = try? JSONDecoder.api.decode(DraftReply.self, from: data) { conflict = theirs }
            return false
        } catch {
            problem = (error as? APIError)?.message ?? error.localizedDescription
            if (error as? APIError)?.signedOut == true { session.signOut(local: true) }
            return false
        }
    }

    func saveAndPublish() async {
        guard await save() else { return }
        busy = true
        defer { busy = false }
        var refused: String?
        let failed = await session.run {
            // retry: from its own screen a draft is sent even if eBay refused it last time
            let r: PublishReply = try await API.shared.send("POST", "/drafts/publish", ["skus": [sku], "retry": true])
            done = r.successes.isEmpty ? nil : r.successes.joined(separator: "\n")
            refused = r.failures.isEmpty ? nil : r.failures.joined(separator: "\n")
        }
        await load()
        if let reason = failed ?? refused { problem = reason; done = nil }  // load() clears problems; keep this one
    }

    func applyAnswers() async {
        guard let version = loaded?.version else { return }
        let given = questions.compactMap { q in answers[q].flatMap { $0.trimmingCharacters(in: .whitespaces).isEmpty ? nil : ["question": q, "answer": $0] } }
        busy = true
        defer { busy = false }
        problem = await session.run {
            let r: DraftReply = try await API.shared.send("POST", "/drafts/\(API.part(sku))/answers", ["version": version, "answers": given])
            fill(r)
            done = "Answers applied. " + (r.summary ?? "")
        }
    }

    func updateEstimate() async {
        busy = true
        defer { busy = false }
        problem = await session.run {
            fill(try await API.shared.send("POST", "/drafts/\(API.part(sku))/comps", as: DraftReply.self))
            done = "Price estimate updated."
        }
    }
}

struct PhotoIndex: Identifiable { let index: Int; var id: Int { index } }

/// A draft's photos full screen, swipe between them.
struct PhotoViewer: View {
    @Environment(\.dismiss) private var dismiss
    let photos: [Photo]
    @State var start: Int
    var body: some View {
        NavigationStack {
            TabView(selection: $start) {
                ForEach(Array(photos.enumerated()), id: \.offset) { n, p in
                    AuthImage(path: p.url, fit: true).tag(n)
                }
            }
            .tabViewStyle(.page)
            .background(.black)
            .toolbar { Button("Done") { dismiss() } }
        }
    }
}
