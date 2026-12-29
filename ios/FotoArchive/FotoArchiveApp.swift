import SwiftUI

@main
struct FotoArchiveApp: App {
    @StateObject private var account = Account()
    @Environment(\.scenePhase) private var phase
    var body: some Scene {
        WindowGroup {
            ZStack {
                Aurora()
                if let api = account.api {
                    LibraryView(api: api).id(ObjectIdentifier(api))
                } else {
                    LoginView()
                }
                if phase != .active {
                    Color.black.ignoresSafeArea().overlay { BrandMark() }
                }
            }
            .environmentObject(account)
            .preferredColorScheme(.dark)
            .tint(.glacier)
            .environment(\.locale, Locale(identifier: "ru_RU"))
            #if FA_FIXTURE && DEBUG && targetEnvironment(simulator)
            .overlay { if ProcessInfo.processInfo.arguments.contains("--test-photos") { PhotoKitTest() } }
            #endif
        }
    }
}

extension Color {
    static let glacier = Color(red: 0.30, green: 0.94, blue: 0.79)
    static let ink = Color(red: 0.035, green: 0.065, blue: 0.095)
}
struct Aurora: View {
    var body: some View {
        ZStack {
            Color.ink
            RadialGradient(colors: [.teal.opacity(0.35), .clear], center: .topLeading, startRadius: 5, endRadius: 490)
            RadialGradient(colors: [.indigo.opacity(0.28), .clear], center: .bottomTrailing, startRadius: 10, endRadius: 380)
        }.ignoresSafeArea()
    }
}
struct BrandMark: View {
    var body: some View {
        Image(systemName: "photo.stack.fill").font(.system(size: 45, weight: .medium))
            .foregroundStyle(.linearGradient(colors: [.white, .glacier], startPoint: .topLeading, endPoint: .bottomTrailing))
            .shadow(color: .glacier.opacity(0.42), radius: 22)
            .frame(width: 84, height: 84)
            .background(Color.glacier.opacity(0.12), in: .rect(cornerRadius: 26))
            .overlay(RoundedRectangle(cornerRadius: 26).stroke(Color.glacier.opacity(0.4), lineWidth: 1))
    }
}
@MainActor
final class Account: ObservableObject {
    @Published var api: ArchiveAPI?
    @Published var busy = false
    @Published var message = ""
    @Published var user = ""
    @Published var address = ""
    @Published var pin = ""
    init() {
        // A killed share sheet or a suspended PhotoKit export may leave a
        // temporary copy behind. Never scan or touch the user's media library.
        let temp = FileManager.default.temporaryDirectory
        if let files = try? FileManager.default.contentsOfDirectory(at: temp, includingPropertiesForKeys: nil) {
            for file in files where file.lastPathComponent.hasPrefix("FA-upload-") || file.lastPathComponent.hasPrefix("FA-share-") {
                try? FileManager.default.removeItem(at: file)
            }
        }
        let saved = UserDefaults.standard
        func value(_ key: String) -> String {
            saved.string(forKey: key) ?? (Bundle.main.object(forInfoDictionaryKey: key) as? String ?? "")
        }
        address = value("FAServer")
        user = value("FAAccount")
        pin = value("FAPin")
    }
    func login(_ password: String) async {
        guard !busy else { return }
        busy = true; message = ""
        defer { busy = false }
        do {
            let client = ArchiveAPI(try Endpoint(address, pin: pin))
            let body = Login(user: user.trimmingCharacters(in: .whitespacesAndNewlines), password: password)
            let _: ArchiveAccount = try await client.post("login", body)
            let _: ArchiveAccount = try await client.get("/api/me")
            client.expired = { [weak self, weak client] in
                guard let self, let client, self.api === client else { return }
                self.disconnect()
                self.message = "Время сеанса истекло. Войдите снова."
            }
            let saved = UserDefaults.standard
            saved.set(address, forKey: "FAServer")
            saved.set(user, forKey: "FAAccount")
            saved.set(pin, forKey: "FAPin")
            api = client
        } catch {
            if let error = error as? URLError, [.secureConnectionFailed, .serverCertificateUntrusted, .cancelled, .userCancelledAuthentication].contains(error.code) {
                message = "Не удалось подтвердить сертификат. Проверьте адрес и отпечаток сервера."
            } else { message = error.localizedDescription }
        }
    }
    func disconnect() {
        guard let old = api else { return }
        api = nil
        Task {
            let _: NoBody? = try? await old.post("logout", NoBody())
            old.close()
        }
    }
}

struct LoginView: View {
    @EnvironmentObject private var account: Account
    @State private var password = ""
    @State private var settings = false
    private var ready: Bool {
        !password.isEmpty && !account.address.isEmpty && !account.user.isEmpty && !account.busy
    }
    private func submit() {
        guard ready else { return }
        Task { await account.login(password); password = "" }
    }
    var body: some View {
        GeometryReader { geo in
            ScrollView {
                VStack(spacing: 20) {
                    BrandMark()
                    Text("FotoArchive").font(.system(size: 35, weight: .bold, design: .rounded))
                    VStack(spacing: 16) {
                        LabelField(icon: "person") {
                            TextField("Имя пользователя", text: $account.user).textContentType(.username)
                        }
                        LabelField(icon: "lock") {
                            SecureField("Пароль", text: $password).textContentType(.password)
                                .onSubmit(submit)
                        }
                        if settings || account.address.isEmpty {
                            LabelField(icon: "server.rack") {
                                TextField("Сервер с портом", text: $account.address).keyboardType(.URL)
                            }
                            VStack(alignment: .leading, spacing: 6) {
                                Text("Отпечаток сертификата · SHA-256").font(.caption).foregroundStyle(.secondary)
                                LabelField(icon: "checkmark.shield") {
                                    TextField("Если сертификат самоподписанный", text: $account.pin)
                                        .font(.footnote).textInputAutocapitalization(.characters)
                                }
                            }
                        }
                    }
                    .textInputAutocapitalization(.never).autocorrectionDisabled().disabled(account.busy)
                    if !account.message.isEmpty {
                        Text(account.message).foregroundStyle(.orange).font(.footnote)
                    }
                    Button(action: submit) {
                        Group {
                            if account.busy { ProgressView().tint(Color.ink) }
                            else { Text("Войти").bold() }
                        }.frame(maxWidth: .infinity).frame(height: 52)
                    }
                    .background(Color.glacier.opacity(ready ? 1 : 0.42), in: .rect(cornerRadius: 16))
                    .foregroundStyle(Color.ink).disabled(!ready)
                    Button {
                        withAnimation { settings.toggle() }
                    } label: {
                        Label(settings ? "Скрыть настройки" : "Настройки сервера", systemImage: "slider.horizontal.3")
                            .font(.subheadline)
                    }
                }
                .padding(.vertical, 28).frame(maxWidth: 390).padding(.horizontal, 28)
                .frame(maxWidth: .infinity, minHeight: geo.size.height)
            }.scrollDismissesKeyboard(.interactively)
        }.onAppear { settings = account.address.isEmpty }
    }
}
struct LabelField<Content: View>: View {
    let icon: String
    @ViewBuilder var content: () -> Content
    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: icon).foregroundStyle(Color.glacier).frame(width: 22)
            content()
        }
        .padding(16).background(.white.opacity(0.07), in: .rect(cornerRadius: 16))
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(.white.opacity(0.12)))
    }
}
