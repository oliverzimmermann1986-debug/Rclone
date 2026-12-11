import SwiftUI

struct CloudTransferView: View {
    private enum Endpoint: String, Identifiable {
        case source, destination
        var id: Self { self }
    }

    @EnvironmentObject private var model: AppModel
    @State private var source = ""
    @State private var destination = ""
    @State private var picking: Endpoint?
    @State private var starting = false
    @State private var error: String?
    @State private var jobID: Int?

    private var ready: Bool {
        !source.isEmpty && !destination.isEmpty
            && !destination.hasSuffix(":") && !destination.hasSuffix(":/")
            && source.split(separator: ":").first?.lowercased() != destination.split(separator: ":").first?.lowercased()
    }

    var body: some View {
        Form {
            Section {
                endpointRow("Quelle", path: source, endpoint: .source)
                endpointRow("Ziel", path: destination, endpoint: .destination)
            } header: {
                Text("Ordner")
            } footer: {
                Text("Wähle zwei verschiedene Cloud-Verbindungen und einen Zielordner.")
            }
            Section {
                Button("Kopieren und prüfen", action: start)
                    .disabled(!ready || starting || model.isDemoMode)
                if starting {
                    ProgressView("Cloud-Umzug wird gestartet")
                }
                if let jobID {
                    Button("Lauf ansehen") { model.requestRunNavigation(id: jobID) }
                }
                if let error {
                    Text(error).foregroundStyle(.red)
                }
            } footer: {
                Text("Vorhandene Dateien werden weder gelöscht noch überschrieben. Die Prüfung liest den Inhalt beider Kopien und kann Cloud-Datenverkehr verursachen.")
            }
        }
        .navigationTitle("Cloud-Umzug")
        .sheet(item: $picking) { endpoint in
            PathBrowserSheet(kind: .remote, initialPath: endpoint == .source ? source : destination) { path in
                if endpoint == .source { source = path }
                else { destination = path }
            }
            .environmentObject(model)
        }
    }

    private func endpointRow(_ label: String, path: String, endpoint: Endpoint) -> some View {
        Button {
            picking = endpoint
        } label: {
            VStack(alignment: .leading, spacing: 4) {
                Text(label)
                Text(path.isEmpty ? "Cloud-Ordner auswählen" : path)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
        }
        .disabled(starting || model.isDemoMode)
    }

    private func start() {
        guard ready, !starting else { return }
        starting = true
        error = nil
        jobID = nil
        let requestSource = source
        let requestDestination = destination
        Task {
            defer { starting = false }
            do {
                let result = try await model.withCurrentClient {
                    try await $0.startCloudTransfer(source: requestSource, destination: requestDestination)
                }
                guard result.ok, let id = result.jobID else {
                    error = result.error ?? "Cloud-Umzug konnte nicht gestartet werden."
                    return
                }
                jobID = id
            } catch is CancellationError {
            } catch {
                self.error = error.localizedDescription
            }
        }
    }
}
