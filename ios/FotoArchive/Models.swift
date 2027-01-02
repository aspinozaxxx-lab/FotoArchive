import Foundation

struct ArchiveAccount: Codable { let user: String }
struct Login: Encodable { let user, password: String }
struct NoBody: Codable {}
struct Page: Decodable {
    let items: [Asset]
    let total, files, offset: Int
    let more: Bool
    let points: [PlacePoint]?
}

struct PlacePoint: Decodable {
    let latitude, longitude: Double
    let count: Int
    let manual_count: Int?
}
struct Face: Decodable, Hashable, Identifiable {
    let id: String
    let box: [Double]
    let asset_id, file_version, timestamp_ms: Int?
    let inside_filter: Bool?
}

struct Asset: Decodable, Identifiable, Hashable {
    let id: Int
    let version: Int
    let filename: String
    let media_kind: String
    let folder, captured_at, camera, description: String?
    let width, height, size, duration_ms, live_id, live_version, stack_count: Int?
    let stack_key: String?
    let faces: [Face]?
    let geo_text, user_place: String?
    var isLive: Bool { live_id != nil && live_version != nil }
    var isVideo: Bool { media_kind == "video" }
    var isPhone: Bool { id >= 1_000_000_000_000 }
    var date: String {
        guard let raw = captured_at, raw.count >= 10 else { return "Дата неизвестна" }
        let parts = raw.prefix(10).split(separator: "-")
        return parts.count == 3 ? parts.reversed().joined(separator: ".") : String(raw.prefix(10))
    }
    func path(_ kind: String, motion: Bool = false) -> String {
        let pair = motion || kind == "live" || kind == "hover"
        let key = pair ? (live_id ?? id) : id
        let v = pair ? (live_version ?? version) : version
        return "/media/\(kind)/\(key)/\(v)"
    }
}

struct NamedItem: Decodable, Identifiable {
    let id, name: String
    let total: Int?
}
struct Folder: Decodable, Identifiable {
    let name: String
    let count: Int
    var id: String { name }
    init(from decoder: Decoder) throws {
        var c = try decoder.unkeyedContainer()
        name = try c.decode(String.self)
        count = try c.decode(Int.self)
    }
}
struct Navigation: Decodable {
    let people, collections: [NamedItem]
    let folders: [Folder]
    let cameras, formats: [String]
    let bounds: [String?]?
    let dates: [MonthCount]?
    let status: [String:Int]?
}
struct MonthCount: Decodable { let month: String?; let count: Int }
struct Counts: Decodable { let folders: [Folder]; let dates: [MonthCount]; let media: [String:Int] }
struct Query: Equatable, Encodable {
    var q = "", media_kind = "", folder = "", collection_id = "", camera = "", `extension` = ""
    var date_from = "", date_to = ""
    var similar = 0
    var people: [String] = []
    var examples: [String] = [], rejected: [String] = []
    var place = "", geo_bounds = ""
    var has_gps = false
    var any = false, unknown_date = false, stacks = true
    var sort = "newest"
    var expanded: [String] = []
    var offset = 0, limit = 72
    var ranked: Bool { !q.isEmpty || similar != 0 || !people.isEmpty || !examples.isEmpty }
    mutating func clearSearch() {
        q = ""; similar = 0; people = []; examples = []; rejected = []; any = false; expanded = []
    }
    mutating func faces(_ yes: [String], excluding no: [String] = []) {
        clearSearch()
        examples = yes
        if !yes.isEmpty { rejected = no.filter { !yes.contains($0) } }
    }
    mutating func normalize() {
        if !ranked && sort == "relevance" { sort = "newest" }
        if unknown_date { date_from = ""; date_to = "" }
        if examples.isEmpty { rejected = [] }
        if people.isEmpty { any = false }
    }
    var filtersOn: Bool {
        var clean = self
        clean.q = ""; clean.media_kind = ""; clean.expanded = []; clean.offset = 0
        clean.stacks = true; clean.sort = "newest"
        return clean != Query()
    }
    mutating func search(_ text: String) {
        q = String(text.trimmingCharacters(in: .whitespacesAndNewlines).prefix(360))
        if !q.isEmpty { people = []; similar = 0; examples = []; rejected = []; any = false }
        expanded = []
    }
    mutating func toggle(_ id: String) {
        q = ""; similar = 0; expanded = []; examples = []; rejected = []
        if people.contains(id) { people.removeAll { $0 == id } }
        else if people.count < 8 { people.append(id) }
    }
}
