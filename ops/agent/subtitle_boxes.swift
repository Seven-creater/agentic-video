import Foundation
import AVFoundation
import Vision
import CoreVideo
struct Box: Codable { let x: Double; let y: Double; let w: Double; let h: Double; let text: String }
let args=CommandLine.arguments
let asset=AVURLAsset(url:URL(fileURLWithPath:args[1]))
let reader=try AVAssetReader(asset:asset)
let track=asset.tracks(withMediaType:.video)[0]
let output=AVAssetReaderTrackOutput(track:track,outputSettings:[kCVPixelBufferPixelFormatTypeKey as String:kCVPixelFormatType_32BGRA])
reader.add(output); reader.startReading()
var frames = [String:[Box]](), n = 0
while let sample=output.copyNextSampleBuffer() {
    if n % 3 == 0, let pixel = CMSampleBufferGetImageBuffer(sample) {
        try autoreleasepool {
            let req = VNRecognizeTextRequest()
            req.recognitionLevel = .accurate
            req.recognitionLanguages=["zh-Hans","ja","en-US"]
            req.usesLanguageCorrection=false
            req.minimumTextHeight=0.009
            req.regionOfInterest=CGRect(x:0.03,y:0.0,width:0.94,height:0.34)
            try VNImageRequestHandler(cvPixelBuffer:pixel, orientation:.up).perform([req])
            frames[String(n)]=(req.results ?? []).compactMap { obs in
                let b=obs.boundingBox
                guard let t=obs.topCandidates(1).first, b.width>0.007, b.height>0.007 else { return nil }
                return Box(x:b.minX,y:1-b.maxY,w:b.width,h:b.height,text:t.string)
            }
        }
    }
    n+=1
}
if reader.status != .completed { throw reader.error ?? NSError(domain:"video",code:1) }
let data=try JSONEncoder().encode(frames); try data.write(to:URL(fileURLWithPath:args[2]),options:.atomic)
print(n, frames.count)
