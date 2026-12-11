import SwiftUI
import UIKit

struct AlbumBackupSection: View {
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var albumBackup: AlbumBackupModel
    let scope: VaultQueueScope?
    let pairName: String

    var body: some View {
        if let accountKey = AlbumBackupModel.accountKey(for: model) {
            Section {
                NavigationLink {
                    AlbumBackupSetupView(scope: scope, pairName: pairName, accountKey: accountKey)
                } label: {
                    Label("Album-Sicherung", systemImage: "photo.stack")
                }
                if let plan = albumBackup.plans[accountKey] {
                    LabeledContent("Ausgewähltes Album", value: plan.title)
                    if albumBackup.activePlan(for: model) == nil, model.config != nil {
                        Text("Der bisherige Datenweg ist nicht mehr aktiv oder sein Ziel wurde geändert.")
                            .foregroundStyle(.orange)
                    } else if let message = albumBackup.messages[accountKey] {
                        Text(message)
                            .foregroundStyle(.secondary)
                            .accessibilityAddTraits(.updatesFrequently)
                    }
                }
            } footer: {
                Text("Sichert neue Fotos und Videos beim Öffnen der App.")
            }
        }
    }
}

private struct AlbumBackupSetupView: View {
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var albumBackup: AlbumBackupModel
    @Environment(\.openURL) private var openURL
    @State private var choices: [AlbumBackupChoice]?
    @State private var accessUnavailable = false
    @State private var loading = false
    @State private var selectedAlbum: AlbumBackupChoice?
    let scope: VaultQueueScope?
    let pairName: String
    let accountKey: String

    var body: some View {
        Form {
            if let plan = albumBackup.plans[accountKey] {
                Section("Aktive Auswahl") {
                    LabeledContent("Album", value: plan.title)
                    LabeledContent("Ziel", value: plan.scope.destinationDescription)
                    Button("Automatische Sicherung beenden", role: .destructive) {
                        albumBackup.stop(accountKey: accountKey)
                    }
                }
            }
            if let scope, valid(scope) {
                chooseAlbum(scope)
            } else {
                Section {
                    Text("Wähle im Geräte-Vault zuerst einen aktiven Datenweg und bestätige gegebenenfalls die lokale Ablage.")
                        .foregroundStyle(.secondary)
                }
            }
        }
        .navigationTitle("Album-Sicherung")
        .navigationBarTitleDisplayMode(.inline)
    }

    private func chooseAlbum(_ scope: VaultQueueScope) -> some View {
        Section {
            LabeledContent("Datenweg", value: pairName)
            LabeledContent("Ziel", value: scope.destinationDescription)
            if loading {
                ProgressView("Fotoalben werden geladen …")
            } else if let choices, !choices.isEmpty {
                Picker("Fotoalbum", selection: Binding(
                    get: { selectedAlbum?.id },
                    set: { id in selectedAlbum = choices.first(where: { $0.id == id }) }
                )) {
                    Text("Auswählen").tag(nil as String?)
                    ForEach(choices) { album in
                        Text(album.title).tag(Optional(album.id))
                    }
                }
                Button("Album-Sicherung aktivieren") {
                    guard let selectedAlbum, valid(scope) else { return }
                    albumBackup.enroll(selectedAlbum, scope: scope)
                    self.selectedAlbum = nil
                }
                .disabled(selectedAlbum == nil)
            } else if choices?.isEmpty == true {
                Text("In der Fotos-App wurde noch kein Album angelegt.")
                    .foregroundStyle(.secondary)
            } else {
                Button(accessUnavailable ? "Fotozugriff erneut prüfen" : "Fotoalben anzeigen") {
                    Task { await readChoices() }
                }
                if accessUnavailable {
                    Text("iOS benötigt vollen Zugriff, um deine Alben zu lesen. Sicherpfad sichert das ausgewählte Album.")
                        .foregroundStyle(.secondary)
                    Button("iOS-Einstellungen öffnen") {
                        if let url = URL(string: UIApplication.openSettingsURLString) { openURL(url) }
                    }
                }
            }
        } header: {
            Text("Album auswählen")
        } footer: {
            Text("Beim ersten Lauf sichert die App vorhandene Fotos und Videos. Danach prüft sie beim Öffnen auf neue Dateien. Originale aus iCloud-Fotos können dabei heruntergeladen werden.")
        }
    }

    private func valid(_ scope: VaultQueueScope) -> Bool {
        guard AlbumBackupModel.accountKey(for: model) == accountKey, scope.accountKey == accountKey,
              let pair = model.config?.backup.pairs.first(where: { $0.enabled && $0.id == scope.pairID })
        else { return false }
        return pair.local == scope.source && pair.remote == scope.target && pair.direction == scope.direction
    }

    @MainActor private func readChoices() async {
        guard !loading else { return }
        loading = true
        defer { loading = false }
        choices = await AlbumBackupModel.albumChoices()
        accessUnavailable = choices == nil
    }
}
