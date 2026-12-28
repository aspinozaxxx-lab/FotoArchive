import Foundation

struct ArchiveAccount: Codable { let user: String }
struct Login: Encodable { let user, password: String }
struct NoBody: Codable {}
struct Page: Decodable {
    let items: [Asset]
    let total, files, offset: Int
    let more: Bool
}

struct Asset: Decodable, Identifiable, Hashable {
    let id: Int
    let version: Int
    let filename: String
    let media_kind: String
    let folder, captured_at, camera, description: String?
    let width, height, size, duration_ms, live_id, live_version, stack_count: Int?
    let stack_key: String?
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
    var years: [(name: String, count: Int)] {
        let groups = Dictionary(grouping: folders) { String($0.name.split(separator: "/").first ?? "") }
        return groups.keys.sorted(by: >).filter { !$0.isEmpty }.map { name in
            (name, groups[name, default: []].reduce(0) { $0 + $1.count })
        }
    }
}
struct Query: Equatable, Encodable {
    var q = "", media_kind = "", folder = "", collection_id = "", camera = "", `extension` = ""
    var date_from = "", date_to = ""
    var similar = 0
    var people: [String] = []
    var any = false, unknown_date = false, stacks = true
    var sort = "newest"
    var expanded: [String] = []
    var offset = 0, limit = 72
    var ranked: Bool { !q.isEmpty || similar != 0 || !people.isEmpty }
    var filtersOn: Bool {
        var clean = self
        clean.q = ""; clean.media_kind = ""; clean.expanded = []; clean.offset = 0
        return clean != Query()
    }
    mutating func search(_ text: String) {
        q = String(text.trimmingCharacters(in: .whitespacesAndNewlines).prefix(360))
        if !q.isEmpty { people = []; similar = 0 }
        expanded = []
    }
    mutating func toggle(_ id: String) {
        q = ""; similar = 0; expanded = []
        if people.contains(id) { people.removeAll { $0 == id } }
        else if people.count < 8 { people.append(id) }
    }
}
