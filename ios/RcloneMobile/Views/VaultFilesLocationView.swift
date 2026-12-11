import SwiftUI

struct VaultFilesLocationView: View {
    @EnvironmentObject private var model: AppModel
    @State private var credential: VaultFilesCredential?
    @State private var isUpdating = false
    @State private var errorMessage: String?

    private var server: URL? {
        try? APIClient.normalizedServerURL(model.serverAddress)
    }

    private var httpsAvailable: Bool { server?.scheme == "https" }

    var body: some View {
        List {
            Section {
                if let credential {
                    LabeledContent("Status", value: credential.isExpired ? "Freigabe abgelaufen" : "Freigegeben")
                    if !credential.isExpired {
                        LabeledContent("Gültig bis") {
                            Text(Date(timeIntervalSince1970: credential.expiresAt), format: .dateTime.day().month().hour().minute())
                        }
                        Button("Dateiliste aktualisieren", systemImage: "arrow.clockwise") {
                            VaultFilesLocation.signalChanges()
                        }
                    }
                } else {
                    LabeledContent("Status", value: "Deaktiviert")
                }

                if httpsAvailable {
                    if credential == nil || credential?.isExpired == true {
                        Button(credential == nil ? "Standort aktivieren" : "Freigabe erneuern") {
                            Task { await enable() }
                        }
                    }
                } else {
                    Text("Melde dich über die HTTPS-Adresse deines Servers an, um den Standort zu aktivieren.")
                        .foregroundStyle(.secondary)
                }

                if credential != nil {
                    Button("Standort deaktivieren", role: .destructive) {
                        Task { await disable() }
                    }
                }
                if isUpdating { ProgressView().accessibilityLabel("Dateien-Freigabe wird geändert") }
            } header: {
                Text("Sicherpfad als Standort")
            } footer: {
                Text("Unter Dateien → Durchsuchen → Sicherpfad kannst du verifizierte Sicherungen aus dem Geräte-Vault öffnen und teilen. Der Standort erlaubt nur Lesezugriff.")
            }
            .disabled(isUpdating)
            if let errorMessage {
                Section {
                    Label(errorMessage, systemImage: "exclamationmark.circle")
                        .foregroundStyle(.red)
                        .accessibilityAddTraits(.updatesFrequently)
                }
            }
        }
        .navigationTitle("Dateien-App")
        .onAppear { credential = VaultFilesKeychain.load() }
    }

    private func enable() async {
        guard let server, httpsAvailable, !isUpdating else { return }
        isUpdating = true
        errorMessage = nil
        defer {
            isUpdating = false
            credential = VaultFilesKeychain.load()
        }
        do {
            try await model.activateVaultFilesLocation(server: server)
        } catch is CancellationError {
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func disable() async {
        guard !isUpdating else { return }
        isUpdating = true
        errorMessage = nil
        defer {
            isUpdating = false
            credential = VaultFilesKeychain.load()
        }
        do { try await VaultFilesLocation.deactivate() }
        catch { errorMessage = error.localizedDescription }
    }
}
