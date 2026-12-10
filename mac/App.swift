import AppKit
import SwiftUI
import UniformTypeIdentifiers

@main
struct Citedwhere: App {
    var body: some Scene {
        Window("citedwhere", id: "library") {
            LibraryView()
                .frame(minWidth: 620, minHeight: 470)
        }
        .defaultSize(width: 710, height: 525)
    }
}

private struct CommandResult: Sendable {
    let code: Int32
    let message: String

    static func run(_ arguments: [String]) -> CommandResult {
        let engine = Bundle.main.resourceURL!.appendingPathComponent("engine/citations")
        let task = Process()
        task.executableURL = engine
        task.arguments = arguments
        let output = Pipe()
        task.standardOutput = output
        task.standardError = output
        do {
            try task.run()
            let data = output.fileHandleForReading.readDataToEndOfFile()
            task.waitUntilExit()
            return CommandResult(code: task.terminationStatus,
                                 message: String(decoding: data, as: UTF8.self))
        } catch {
            return CommandResult(code: -1, message: error.localizedDescription)
        }
    }
}

private struct LibraryView: View {
    @AppStorage("libraryFolder") private var folder = ""
    @State private var busy = false
    @State private var status = ""
    @State private var details = ""
    @State private var failed = false
    @State private var addingWork = false
    @State private var review: URL?
    private var root: URL { URL(fileURLWithPath: folder, isDirectory: true) }
    private let green = Color(red: 0.13, green: 0.38, blue: 0.31)

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            HStack(spacing: 14) {
                Image(nsImage: NSApplication.shared.applicationIconImage)
                    .resizable()
                    .frame(width: 56, height: 56)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 3) {
                    Text("citedwhere").font(.largeTitle.bold())
                    Text(folder.isEmpty ? "find your citations. keep the evidence." : folder)
                        .foregroundStyle(.secondary).lineLimit(2).truncationMode(.middle)
                        .textSelection(.enabled)
                }
                Spacer()
            }
            Divider()
            if folder.isEmpty {
                Spacer()
                Text("choose a home for your citations").font(.title2.bold())
                Text("create a local folder for your workbook, inbox and papers, or start with a fictional two-page example.")
                    .foregroundStyle(.secondary)
                libraryButtons
                Spacer()
            } else {
                HStack {
                    Button("scan and browse", systemImage: "safari") { run(["open"], "opening library") }
                        .buttonStyle(.borderedProminent).tint(green)
                    Button("show folder", systemImage: "folder") { NSWorkspace.shared.open(root) }
                    Button("open workbook") { openFile("citation_tracker.xlsx") }
                    Spacer()
                    Menu("library") {
                        libraryButtons
                        Divider()
                        Button("validate records") { run(["validate"], "checking records") }
                        Button("recover interrupted filing") { run(["recover"], "recovering files") }
                    }.fixedSize()
                }
                GroupBox {
                    VStack(alignment: .leading, spacing: 12) {
                        Text("tracked publications").font(.headline)
                        HStack {
                            Button("add a publication", systemImage: "plus") { addingWork = true }
                            Button("search for citations", systemImage: "magnifyingglass") {
                                run(["search"], "searching configured providers")
                            }
                        }
                        Divider()
                        Text("inbox").font(.headline)
                        Text("put pdfs in the inbox folder. check the reference pages before applying a review.")
                            .foregroundStyle(.secondary)
                        HStack {
                            Button("open inbox") { openFile("inbox") }
                            Button("apply review…") { chooseReview() }
                            Button("review guide") { openGuide() }
                        }
                    }.padding(12).frame(maxWidth: .infinity, alignment: .leading)
                }
                Spacer(minLength: 0)
            }
            HStack {
                if busy { ProgressView().controlSize(.small) }
                Text(status).foregroundStyle(failed ? Color.red : Color.secondary)
                    .textSelection(.enabled)
                Spacer()
                if !details.isEmpty {
                    Button("show details") {
                        let alert = NSAlert()
                        alert.messageText = status
                        alert.informativeText = String(details.suffix(1800))
                        alert.runModal()
                    }
                }
            }
        }
        .padding(28)
        .disabled(busy)
        .sheet(isPresented: $addingWork) {
            PublicationForm { args in run(args, "adding publication") }
        }
        .alert("file this reviewed paper?", isPresented: Binding(
            get: { review != nil }, set: { if !$0 { review = nil } }
        ), presenting: review) { url in
            Button("apply review") { run(["apply", url.path], "filing paper") }
            Button("cancel", role: .cancel) {}
        } message: { url in
            Text("use \(url.lastPathComponent) to update the workbook and file the inbox pdf after checking its references.")
        }
    }

    @ViewBuilder private var libraryButtons: some View {
        Button("new library…") { chooseFolder(create: true) }
        Button("open library…") { chooseFolder(create: false) }
        Button("try the demo…") { chooseFolder(create: true, demo: true) }
    }

    private func openFile(_ name: String) {
        if !NSWorkspace.shared.open(root.appendingPathComponent(name)) {
            status = "could not open \(name). check the library folder."
            failed = true
            details = ""
        }
    }

    private func openGuide() {
        NSWorkspace.shared.open(URL(string: "https://github.com/mehmet-bicakci/citedwhere#collect-and-review-papers")!)
    }

    private func chooseFolder(create: Bool, demo: Bool = false) {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.message = create ? "choose where to create a new library folder" : "choose a citedwhere library folder"
        guard panel.runModal() == .OK, let parent = panel.url else { return }
        if !create {
            run(["refresh"], "opening library", destination: parent)
            return
        }
        let name = demo ? "citedwhere demo" : "citedwhere"
        var target = parent.appendingPathComponent(name)
        var number = 2
        while FileManager.default.fileExists(atPath: target.path) {
            target = parent.appendingPathComponent("\(name) \(number)")
            number += 1
        }
        run([demo ? "--demo" : "init", target.path], "creating library", destination: target)
    }

    private func chooseReview() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.json]
        panel.directoryURL = root
        if panel.runModal() == .OK { review = panel.url }
    }

    private func run(_ arguments: [String], _ label: String, destination: URL? = nil) {
        let path = destination?.path ?? folder
        let creating = arguments.first == "init" || arguments.first == "--demo"
        let command = creating ? arguments : ["--library", path] + arguments
        busy = true
        failed = false
        status = label + "…"
        details = ""
        Task {
            let result = await Task.detached { CommandResult.run(command) }.value
            busy = false
            details = result.message
            failed = result.code != 0
            if failed {
                status = arguments.first == "search" && result.code == 1
                    ? "partial search. open the browser for coverage."
                    : "could not finish. see details."
                return
            }
            if let destination {
                folder = destination.path
                status = arguments.first == "--demo"
                    ? "demo ready. check page 2 in the inbox, then apply review.json."
                    : "library ready"
            } else {
                status = "completed · \(label)"
            }
        }
    }
}

private struct PublicationForm: View {
    @Environment(\.dismiss) private var dismiss
    @State private var title = ""
    @State private var authors = ""
    @State private var year = ""
    @State private var doi = ""
    let save: ([String]) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("add a publication").font(.title2.bold())
            Form {
                TextField("title", text: $title)
                TextField("authors", text: $authors, prompt: Text("separate names with a semicolon"))
                TextField("year", text: $year)
                TextField("doi (optional)", text: $doi)
            }
            HStack {
                Spacer()
                Button("cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("add publication") {
                    dismiss()
                    save(["add-work", "--title", title, "--authors", authors, "--year", year, "--doi", doi])
                }
                .keyboardShortcut(.defaultAction)
                .disabled(title.isEmpty || authors.isEmpty || year.count != 4 || Int(year) == nil)
            }
        }.padding(24).frame(width: 480)
    }
}
