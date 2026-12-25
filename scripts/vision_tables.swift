// Structured document/table recognition via the Swift-only Vision API
// (RecognizeDocumentsRequest, macOS 26+). Output: one JSON object on stdout:
//   {"documents": [{"text": "...", "tables": [{"rows": [[{text,rowRange,columnRange}]]}]}]}
// Usage: vision_tables_bin page.png
import Foundation
import Vision

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

guard CommandLine.arguments.count > 1 else {
    fail("usage: vision_tables_bin IMAGE")
}
let path = CommandLine.arguments[1]
guard FileManager.default.fileExists(atPath: path) else {
    fail("no such file: \(path)")
}

let sem = DispatchSemaphore(value: 0)
Task {
    do {
        let req = RecognizeDocumentsRequest()
        let handler = ImageRequestHandler(URL(fileURLWithPath: path))
        let observations = try await handler.perform(req)
        var documents: [[String: Any]] = []
        for obs in observations {
            let doc = obs.document
            var tables: [[String: Any]] = []
            for table in doc.tables {
                var rows: [[[String: Any]]] = []
                for row in table.rows {
                    rows.append(row.map { cell in
                        [
                            "text": cell.content.text.transcript,
                            "rowRange": [cell.rowRange.lowerBound, cell.rowRange.upperBound],
                            "columnRange": [cell.columnRange.lowerBound, cell.columnRange.upperBound],
                        ]
                    })
                }
                tables.append(["rows": rows])
            }
            documents.append(["text": doc.text.transcript, "tables": tables])
        }
        let payload: [String: Any] = ["documents": documents]
        let data = try JSONSerialization.data(withJSONObject: payload, options: [])
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write("\n".data(using: .utf8)!)
    } catch {
        fail("vision_tables: \(error)")
    }
    sem.signal()
}
sem.wait()
