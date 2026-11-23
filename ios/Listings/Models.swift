import Foundation

// The JSON the server sends (docs/API.md). Keys arrive in snake_case and are decoded as camelCase.
// Unknown fields are ignored, so the server can add fields without breaking the app.

struct User: Codable, Equatable { let id: Int; let name: String; let role: String }
struct TokenReply: Codable { let token: String; let user: User }
struct MeReply: Codable { let user: User }

struct Item: Codable, Identifiable, Hashable {
    var id: String { sku }
    let sku: String
    let title: String?
    let status: String
    let tote: String?
    let price: Double?
    let quantity: Int?
    let notes: String?
    let missingSince: String?
    let daysListed: Int?
    let suggestedPrice: Double?
    var condition: String? = nil
    var category: String? = nil
    var cost: Double? = nil
    var costNote: String? = nil
    var listingId: String? = nil
    var relistedAs: String? = nil
    var lastChange: String? = nil
    var imageUrl: String? = nil
}

/// Listings like one of ours for sale on eBay now (GET /items/<sku>/similar?by=image|title).
struct SimilarReply: Codable {
    let by: String
    let query: String?
    let rows: [SimilarListing]
    let summary: SimilarSummary
    let webUrl: String?
    let error: String?
}
struct SimilarListing: Codable, Hashable {
    let title: String
    let price: Double?
    let shipping: Double?
    let total: Double?
    let condition: String?
    let url: String?
    let image: String?
}
struct SimilarSummary: Codable { let count: Int; var median: Double? = nil; var low: Double? = nil; var high: Double? = nil }

/// Any JSON value, for event details whose shape varies.
enum JSONValue: Codable, Hashable {
    case string(String), number(Double), bool(Bool), array([JSONValue]), object([String: JSONValue]), null
    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null }
        else if let b = try? c.decode(Bool.self) { self = .bool(b) }
        else if let n = try? c.decode(Double.self) { self = .number(n) }
        else if let s = try? c.decode(String.self) { self = .string(s) }
        else if let a = try? c.decode([JSONValue].self) { self = .array(a) }
        else { self = .object(try c.decode([String: JSONValue].self)) }
    }
    func encode(to encoder: Encoder) throws {}
    /// Short and readable, like the website's event details.
    var text: String {
        switch self {
        case .string(let s): return s
        case .number(let n): return n == n.rounded() && abs(n) < 1e12 ? String(Int(n)) : String(format: "%.2f", n)
        case .bool(let b): return b ? "yes" : "no"
        case .array(let a): return a.map(\.text).joined(separator: ", ")
        case .object(let o): return o.sorted { $0.key < $1.key }.map { "\($0.key.replacingOccurrences(of: "_", with: " ")): \($0.value.text)" }.joined(separator: "; ")
        case .null: return "empty"
        }
    }
}

struct ItemEvent: Codable, Hashable {
    let at: String
    let action: String
    let fromStatus: String?
    let toStatus: String?
    let actor: String?
    let user: String?
    let data: JSONValue?
}
struct ItemListing: Codable, Hashable { let listingId: String; let env: String?; let price: Double?; let listedAt: String?; let endedAt: String? }
struct ItemSale: Codable, Hashable { let orderId: String; let createdAt: String?; let status: String?; let price: Double?; let quantity: Int?
                                    let tracking: String?; let carrierStatus: String? }
struct ItemFullReply: Codable { let item: Item; let listings: [ItemListing]; let sales: [ItemSale]; let history: [ItemEvent] }
struct ItemsReply: Codable { let items: [Item]; let total: Int }
struct ItemReply: Codable { let item: Item }

struct Tote: Codable, Identifiable, Hashable {
    var id: String { code }
    let code: String
    let kind: String
    let checkedAt: String?
    let onHand: Int?
    let listed: Int?
    let missing: Int?
    let value: Double?
}
struct TotesReply: Codable { let totes: [Tote]; let nextFree: String }
struct ToteReply: Codable { let tote: Tote; let items: [Item] }

struct Note: Codable, Equatable { var tags: [String]; var text: String }
struct Photo: Codable, Hashable { let file: String; let url: String }
struct DraftSummary: Codable, Hashable { let title: String?; let price: Double?; let condition: String?; let needsCheck: [String]? }

struct CaptureItem: Codable, Identifiable, Equatable {
    var id: String { sku }
    let sku: String
    let position: Int
    var photos: [Photo]
    var note: Note
    let drafted: Bool
    let draft: DraftSummary?
    static func == (a: CaptureItem, b: CaptureItem) -> Bool { a.sku == b.sku && a.photos == b.photos && a.note == b.note && a.drafted == b.drafted }
}
struct Batch: Codable, Identifiable, Equatable {
    let id: Int
    let name: String
    let tote: String?
    let createdAt: String
    let finishedAt: String?
    var note: Note?  // the tote note, for every item in the batch
    var items: [CaptureItem]
}
struct BatchReply: Codable { let batch: Batch }
struct BatchesReply: Codable { let batches: [Batch] }
struct NewItemReply: Codable { let sku: String; let batch: Batch }
struct PhotoReply: Codable { let file: String; let added: Bool }
struct NoteTags: Codable { let recent: [String]; let standard: [String] }

struct JobError: Codable, Hashable { let sku: String?; let error: String }
struct Job: Codable, Identifiable {
    let id: Int
    let status: String
    let done: Int
    let total: Int
    let errors: [JobError]
    let costUsd: Double
    var finished: Bool { ["done", "failed", "interrupted"].contains(status) }
}
struct JobReply: Codable { let job: Job }
struct JobStartReply: Codable { let job: Job; let estimateUsd: Double; let noPhotos: [String] }

/// A filter value from the server: a string or a number.
struct FilterValue: Codable, Hashable {
    let text: String
    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if let s = try? c.decode(String.self) { text = s } else if let i = try? c.decode(Int.self) { text = String(i) }
        else { text = String(try c.decode(Double.self)) }
    }
    func encode(to encoder: Encoder) throws { var c = encoder.singleValueContainer(); try c.encode(text) }
}
struct Attention: Codable, Identifiable, Hashable {
    var id: String { key }
    let key: String
    let count: Int
    let what: String
    let list: String
    let filters: [String: FilterValue]
}
struct TodayCount: Codable, Hashable { let label: String; let count: Int }
struct HomeReply: Codable {
    let attention: [Attention]
    let counts: [String: Int]
    let toShip: Int
    let overdue: [String]
    let dueToday: [String]
    let today: [TodayCount]
    let lastSync: String?
}
struct PickItem: Codable, Identifiable, Hashable {
    var id: String { sku }
    let sku: String
    let status: String
    let tote: String?
    let shipBy: String?
    let title: String?
    let missingSince: String?
    let tracking: String?
    let carrierStatus: String?
}
struct PickListReply: Codable { let items: [PickItem]; let total: Int; let lastSync: String? }
struct PackReply: Codable { let changed: [String]; let skipped: [String] }
struct DoneReply: Codable { let done: String }
struct EndedItem: Codable, Hashable { let sku: String; let title: String? }
struct TrackingCounts: Codable { let sent: Int; let delivered: Int }
struct SyncReply: Codable { let orders: Int; let newSales: Int; let ended: [EndedItem]?; let endedError: String?
                            let tracking: TrackingCounts?; let trackingError: String? }
struct CountReply: Codable { let message: String }
