# Sicherheitskorrekturen ab 23. November 2026

## Stand

Aktualisiert am 24. November 2026.

Die Quelltextkorrekturen sind im aktuellen, bereits zuvor veränderten Arbeitsverzeichnis enthalten. Fremde Änderungen wurden nicht zurückgesetzt. `git diff --check` ist sauber; eine unabhängige statische Gegenprüfung fand 42 übereinstimmende Paketpins und den passenden Lockdatei-Digest. Es wurden weder Tests noch Builds oder Geräteprüfungen ausgeführt; die Wirksamkeit im laufenden System ist daher noch nicht bestätigt.

Die Crypt-Tests simulieren seit dem 24. November die privaten RC-Anfragen und enthalten keine Annahme mehr über das frühere geheime JSON in Prozessargumenten. Auch diese Tests sind noch nicht ausgeführt.

Die quellbasierte Ausgangsprüfung vom 20. November erfasste 158 Prüfeinheiten und endete mit **0 bestätigten Schwachstellen** sowie **16 Fällen mit Validierungsbedarf**. Die unten genannten Änderungen härten diese Quellpfade; aus den unbestätigten Hypothesen folgt kein belegter Schweregrad. Die ursprünglichen Detailberichte liegen außerhalb dieses Repositorys unter `C:\Users\Entwickler\security-audit-skill\rclone\run-6`.

## Umgesetzte Korrekturen

| Bereich | Änderung |
| --- | --- |
| Schutz vor Ransomware und Anomalien | Unvollständige lokale Scans stoppen den Lauf. Quarantäne greift auch bei Copy und QuickSync, vor Pre-Hooks und vor dem Prozessstart. Globale Versionspfade werden validiert. |
| Konfiguration und Anmeldung | Löschrechte, Grenzwerte, Filter und die Aktivierung löschender Paare verlangen das aktuelle Passwort. Der iOS-Filtereditor übermittelt es. Ungültige native Passkey-Tickets werden vor der gemeinsamen Konfigurationssperre abgewiesen. |
| Remote-Einrichtung | rclone-RC-Anfragen mit Zugangsdaten laufen über einen privaten Unix-Socket statt über Prozessargumente. Der Browser-Helfer erhält OAuth-Daten über rclone-Umgebungsoptionen; seine Ausgabe ist begrenzt. |
| Daten und Ressourcen | rclone-Listen, Speichergrößen-Abfragen, Anomalie-Messungen, Vault-Remote-Kopien und Textvergleiche haben Ausgabegrenzen und Zeitlimits; der begrenzte Leser behält höchstens 4 KiB der letzten Fehlerausgabe. Der Crypt-Prüfschritt verwirft Verzeichnislisten und Fehlerausgaben, die er nicht benötigt. Die Vault-Zielprüfung liest höchstens die erwartete Größe plus ein Byte. Wiederholte Vault-Dateiabfragen verwenden eine an Dateiidentität und Zeitstempel gebundene Prüfsumme. |
| SQLite und PBS | PBS-Quellen und SQLite-Dateien werden auf austauschbare Pfadvorfahren geprüft. SQLite-URI-Dateinamen werden kodiert. Unlesbare oder unvollständige SQLite-Snapshots stoppen den Sync; vorherige Snapshots bleiben erhalten. |
| Integrität | Audit-Ketten prüfen auch bei begrenzten Abfragen den Vorgänger. Beschädigte Lockdown-Daten blockieren sicherheitsrelevante Aktionen. Geheimnisse in URL-Fragmenten werden redigiert. |
| iOS | OAuth-Rückrufe benötigen den erwarteten Pfad und Status. Dateien-App-Freigaben prüfen Sitzungswechsel; fehlgeschlagene Domain-Entfernungen werden beim nächsten Start erneut versucht. Beendete Live Activities entfernen sensible Anzeigeinhalte unmittelbar. |
| Abhängigkeiten und Release | Der Installer verlangt Python ab 3.11 und rclone ab 1.76.0; die Diagnose warnt vor älterem rclone. FastAPI ist auf die korrigierte Version 0.163.2 mit festem Wheel-Hash aktualisiert, CI prüft Python 3.11 bis 3.13 und verwendet für die produktive OAuth-Konfiguration das gepinnte rclone 1.76.0. Die Webanwendung begrenzt Query-, Header- und Formulareingaben zusätzlich. Codemagic installiert vor der Herkunftsprüfung kein GnuPG mehr nach. |

## Noch zu verifizieren oder extern zu ändern

1. **Integration:** Remote-Einrichtung mit einem echten rclone ab 1.76.0 über Unix-Socket, Python-Regressionstests unter 3.11–3.13, iOS-Build und Gerätetest. Auch die Python-Version des Codemagic-Mac-Images ist zu prüfen. Diese Prüfungen wurden nicht ausgeführt.
2. **Bestehende Server:** Der Installer prüft neue Installationsläufe. Die tatsächlich installierten Versionen auf vorhandenen Servern wurden nicht abgefragt; vor dem nächsten Upgrade sind Python mindestens 3.11 und rclone mindestens 1.76.0 erforderlich. Insbesondere Installationen mit Python 3.10 benötigen eine Laufzeitmigration.
3. **iOS-Dateien-App:** Das Verhalten bereits materialisierter Dateien nach fehlgeschlagener Domain-Entfernung ist vom Betriebssystem abhängig. Der Wiederholungsversuch verbessert die Bereinigung; ein Gerätetest bleibt erforderlich.
4. **Codemagic-Freigabe:** Ob ein ungeschütztes Tag eine geänderte Workflow-Datei mit Signaturrechten starten kann, hängt von GitHub- und Codemagic-Einstellungen ab. Die gehostete Konfiguration konnte wegen eines Fehlers beim lokalen Zugangslader und nicht erreichbarer API nicht verifiziert werden. Tag-Schutz und Zugriff auf Signaturressourcen sind extern zu prüfen.
5. **TLS-Proxy:** `web.secure_cookie: auto` braucht einen korrekt eingetragenen vertrauenswürdigen Proxy. Für eine feste HTTPS-Adresse ist `web.secure_cookie: true` zu setzen. Die tatsächliche Proxy-Konfiguration wurde nicht geprüft.
6. **Rest-Races:** PBS und SQLite verwerfen austauschbare Quellen, verwenden für die eigentliche Client-Öffnung aber weiterhin Pfadnamen. Ein unter demselben Dienstbenutzer parallel manipulierter Pfad ist damit nicht formal ausgeschlossen.
7. **Bisync-Log:** Die im Audit vermutete Einschleusung einer Resync-Meldung konnte aus dem Quelltext nicht belegt werden; die Erkennung ist bereits an Zeitstempel und Zeilenanfang gebunden.

### Nachprüfung am 4. Dezember 2026

- Im vorgesehenen Zielcontainer ist Python 3.13.5 verfügbar. Die dort verfügbare rclone-Version 1.74.4 liegt unter der für den neuen Stand vorgesehenen Mindestversion 1.76.0. Der Sicherpfad-Webdienst war aktiv. Der Container wurde dabei nur gelesen.
- Auf dem Zielserver ist `web.secure_cookie` auf `true` gesetzt. Die Konfiguration enthält zwei vertrauenswürdige Proxy-Einträge und eine HTTPS-WebAuthn-Origin. Der Anmeldeablauf durch den Proxy wurde bei dieser Abfrage nicht getestet.
- Zwei aktive GitHub-Regelsätze erfassen `ios-v*`. Änderungen und Löschungen sind ohne Ausnahmen gesperrt. Die Erstellung ist auf die hinterlegte Repository-Rolle mit Ausnahme beschränkt. Der Codemagic-Appabruf war erreichbar und enthielt keine Angaben zur effektiven Freigabe der Signierressourcen.
- Die Windows-Testsuite unter Python 3.13 meldete 1.775 bestandene und 68 übersprungene Tests. Nach der letzten Korrektur an der Ordnerauswahl bestanden 77 gezielte Tests, drei wurden übersprungen. Die Web-Prüfungen waren erfolgreich.
- Linux-Integrationsprüfung mit rclone 1.76.0, isolierte visuelle Browserprüfung und iPhone-Prüfung der Dateien-App bleiben offen.

Quellen: [rclone RC über Unix-Socket](https://rclone.org/commands/rclone_rcd/), [rclone 1.76.0-Sicherheitshinweis](https://github.com/rclone/rclone/security/advisories/GHSA-m97j-7x65-wh93), [FastAPI-Sicherheitshinweis](https://github.com/fastapi/fastapi/security/advisories/GHSA-f56c-v883-vx8r), [FastAPI 0.163.2 auf PyPI](https://pypi.org/project/fastapi/0.163.2/), [Codemagic-Tag-Trigger](https://docs.codemagic.io/yaml-running-builds/starting-builds-automatically/).
