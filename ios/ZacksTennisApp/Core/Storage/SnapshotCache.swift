import Foundation

protocol SnapshotStoring: Sendable {
    func loadBootstrap() -> IosBootstrapResponse?
    func saveBootstrap(_ payload: IosBootstrapResponse)
    func clear()
}

final class SnapshotCache: SnapshotStoring, Sendable {
    private let fileURL: URL

    init(appGroupID: String, fileManager: FileManager = .default) {
        let baseDir = fileManager.containerURL(forSecurityApplicationGroupIdentifier: appGroupID)
            ?? fileManager.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? fileManager.temporaryDirectory
        self.fileURL = baseDir.appending(path: "zacks_ios_bootstrap_snapshot.json")
    }

    init(fileURL: URL) {
        self.fileURL = fileURL
    }

    func loadBootstrap() -> IosBootstrapResponse? {
        guard let data = try? Data(contentsOf: fileURL) else {
            return nil
        }
        return try? JSONDecoder().decode(IosBootstrapResponse.self, from: data)
    }

    func saveBootstrap(_ payload: IosBootstrapResponse) {
        guard let data = try? JSONEncoder().encode(payload) else {
            return
        }
        let dir = fileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try? data.write(to: fileURL, options: .atomic)
    }

    func clear() {
        try? FileManager.default.removeItem(at: fileURL)
    }
}
