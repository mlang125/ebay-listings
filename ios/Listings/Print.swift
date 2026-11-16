import SwiftUI
import WebKit

/// Tote labels and SKU stickers, printed from the phone with AirPrint. The server makes the same pages
/// the website prints (code or SKU, short title, QR code); the app shows them, then hands them to iOS.
struct PrintSheet: View {
    enum Kind { case labels, stickers }
    @EnvironmentObject var session: Session
    @Environment(\.dismiss) private var dismiss
    let kind: Kind
    let codes: [String]
    @State private var html: String?
    @State private var problem: String?
    @StateObject private var page = PrintPage()

    var what: String { kind == .labels ? (codes.count == 1 ? "Label for \(codes[0])" : "\(codes.count) tote labels")
                                       : (codes.count == 1 ? "Sticker for \(codes[0])" : "\(codes.count) SKU stickers") }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                ProblemRow(text: problem).padding(.horizontal)
                if html != nil { WebPreview(page: page) } else if problem == nil { ProgressView().frame(maxHeight: .infinity) }
                Text(kind == .labels ? "Prints one 4 x 6 in label per tote. Pick the label printer and its 4 x 6 paper."
                                     : "Prints one 2.25 x 1.25 in sticker per item. Pick the sticker printer and its paper size.")
                    .font(.caption).foregroundStyle(.secondary).padding()
            }
            .navigationTitle(what)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Close") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) { Button("Print") { page.print(jobName: what) }.disabled(!page.loaded) }
            }
            .task { await load() }
        }
    }

    func load() async {
        let list = codes.joined(separator: ",")
        let path = kind == .labels ? "/print/labels?codes=" + list : "/print/stickers?skus=" + list
        problem = await session.run {
            let data = try await API.shared.request("GET", path)
            let text = String(decoding: data, as: UTF8.self)
            html = text
            page.load(text, base: API.shared.server)
        }
    }
}

/// The page being printed, kept in one web view so the preview and the printout are the same.
@MainActor
final class PrintPage: NSObject, ObservableObject, WKNavigationDelegate {
    let web = WKWebView()
    @Published var loaded = false

    override init() {
        super.init()
        web.navigationDelegate = self
    }

    func load(_ html: String, base: URL?) {
        loaded = false
        web.loadHTMLString(html, baseURL: base)  // the stylesheet comes from the server
    }

    nonisolated func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        Task { @MainActor in self.loaded = true }
    }

    func print(jobName: String) {
        let info = UIPrintInfo(dictionary: nil)
        info.outputType = .general
        info.jobName = jobName
        let controller = UIPrintInteractionController.shared
        controller.printInfo = info
        controller.printFormatter = web.viewPrintFormatter()
        controller.present(animated: true)
    }
}

struct WebPreview: UIViewRepresentable {
    let page: PrintPage
    func makeUIView(context: Context) -> WKWebView { page.web }
    func updateUIView(_ uiView: WKWebView, context: Context) {}
}
