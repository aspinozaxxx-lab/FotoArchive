import SwiftUI

struct LibraryView: View {
    let api: ArchiveAPI
    @State private var items: [Asset] = []
    @State private var error = ""
    var body: some View {
        List(items) { Text($0.filename) }.overlay { if !error.isEmpty { Text(error) } }.task {
            do {
                let page: Page = try await api.post("page", Query())
                items = page.items
            } catch { self.error = error.localizedDescription }
        }
    }
}
