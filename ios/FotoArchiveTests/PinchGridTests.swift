import XCTest
import SwiftUI
@testable import FotoArchive

final class PinchGridTests: XCTestCase {
    func testAllDensitiesAndBothPatternsTileExactlyOnePeriod() {
        for mosaic in [true,false] {
            for n in 1...20 {
                let p = PinchPattern(width: 393,columns: n,mosaic: mosaic)
                let units = p.tiles.reduce(0) { count,f in
                    count + Int((f.width/p.pitch).rounded())*Int((f.height/p.pitch).rounded())
                }
                XCTAssertEqual(units,n*4)
                for (i,tile) in p.tiles.enumerated() {
                    XCTAssertGreaterThan(tile.width,0)
                    XCTAssertGreaterThanOrEqual(tile.minY,0)
                    XCTAssertLessThanOrEqual(tile.maxX,p.width)
                    XCTAssertLessThan(tile.maxY,p.period)
                    XCTAssertFalse(p.tiles.dropFirst(i+1).contains { tile.intersects($0) })
                    XCTAssertEqual(p.frame(i+p.tiles.count).minY,tile.minY+p.period,accuracy: 0.001)
                }
                XCTAssertEqual(p.height(0),0)
                XCTAssertEqual(p.height(1),p.frame(0).maxY,accuracy: 0.001)
                XCTAssertEqual(p.pageLimit(visibleHeight: p.pitch*200),160)
                XCTAssertEqual(p.pageLimit(visibleHeight: p.pitch),72)
            }
        }
        let m = PinchPattern(width: 393,columns: 5,mosaic: true)
        XCTAssertEqual(m.tiles.count,12)
        XCTAssertEqual(m.tiles.filter { $0.width > m.pitch }.count,2)
        XCTAssertEqual(m.tiles.filter { $0.height > m.pitch }.count,4)
    }

    func testFocalAssetAndBoundedViewportAtDepth() {
        for n in 1...20 {
            for mosaic in [false,true] {
                for index in [91_017,91_018,91_019] {
                    for x: CGFloat in [12,104,197,260,382] {
                        var p = PinchPattern(width: 393,columns: n,mosaic: mosaic)
                        p.align(index: index,x: x)
                        let rect = p.frame(index)
                        let y = p.offset(index:index,fraction:0.33,screenY:235,
                                         count:100_000,viewport:850,extra:6)
                        XCTAssertEqual(rect.minY+0.33*rect.height-y,235,accuracy:0.01)
                        XCTAssertTrue(rect.insetBy(dx:-3,dy:0).contains(CGPoint(x:x,y:y+235)))
                        let view = CGRect(x:0,y:y,width:393,height:850)
                        let visible = p.candidates(in:view,count:100_000)
                        XCTAssertTrue(visible.contains(index))
                        XCTAssertLessThan(visible.count,1100)
                        XCTAssertEqual(p.frame(0).minY,0,accuracy:0.001)
                        if visible.lowerBound > 0 {
                            XCTAssertFalse(p.frame(visible.lowerBound-1).intersects(view))
                        }
                        XCTAssertFalse(p.frame(visible.upperBound).intersects(view))
                        XCTAssertLessThanOrEqual(p.frame(99_999).maxY,p.height(100_000))
                    }
                }
            }
        }
    }

    func testZoomStepsEdgesAndSmallLists() {
        XCTAssertEqual(PinchPattern.zoom(start:3,scale:0.1,current:3),20)
        XCTAssertEqual(PinchPattern.zoom(start:20,scale:30,current:20),1)
        XCTAssertEqual(PinchPattern.zoom(start:3,scale:0.85,current:3),3)
        XCTAssertEqual(PinchPattern.zoom(start:6,scale:0,current:6),6)
        XCTAssertEqual(PinchPattern.zoom(start:6,scale:.nan,current:6),6)
        let p = PinchPattern(width:393,columns:20,mosaic:false)
        XCTAssertEqual(p.offset(index:0,fraction:0.3,screenY:210,count:2,viewport:600,extra:0),0)
        XCTAssertTrue(p.candidates(in:CGRect(x:0,y:-800,width:300,height:50),count:20).isEmpty)
        XCTAssertTrue(p.candidates(in:CGRect(x:0,y:5000,width:300,height:50),count:20).isEmpty)
    }

    func testSelectionCapAndLargePhoneIDs() {
        var ids = Set(0..<500)
        let id = 1_000_000_000_001
        XCTAssertFalse(PinchGrid.toggle(id,in:&ids))
        XCTAssertEqual(ids.count,500)
        XCTAssertTrue(PinchGrid.toggle(1,in:&ids))
        XCTAssertTrue(PinchGrid.toggle(id,in:&ids))
        XCTAssertTrue(ids.contains(id))
        XCTAssertEqual(ids.count,500)
    }

    @MainActor private func grid(in view: UIView) -> UICollectionView? {
        if let cv = view as? UICollectionView, cv.accessibilityIdentifier == "archive.grid" { return cv }
        for child in view.subviews {
            if let cv = grid(in:child) { return cv }
        }
        return nil
    }

    @MainActor func testDensePhoneGridFillsAndRestoresViewerAnchor() async throws {
        let defaults = UserDefaults.standard
        let previous = defaults.object(forKey:"columns")
        defaults.set(20,forKey:"columns")
        defer { defaults.set(previous,forKey:"columns") }
        let api = ArchiveAPI(try Endpoint("https://grid.invalid",pin:""),protocolClasses:[GridPages.self])
        let gallery = Gallery(api:api,phone:true)
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first)
        let window = UIWindow(windowScene:scene)
        let root = UIHostingController(rootView:PinchGrid(gallery:gallery,mosaic:false,choosing:false,
                                                         marked:.constant([])))
        window.rootViewController = root
        window.isHidden = false
        defer { window.isHidden = true; window.rootViewController = nil }
        gallery.start()
        var cv: UICollectionView?
        for _ in 0..<250 {
            try await Task.sleep(nanoseconds:40_000_000)
            cv = grid(in:root.view)
            if let cv, gallery.rows.count > 72, cv.contentSize.height >= cv.bounds.height, !gallery.loading {
                break
            }
        }
        let view = try XCTUnwrap(cv)
        XCTAssertTrue(gallery.error.isEmpty,gallery.error)
        XCTAssertGreaterThan(gallery.rows.count,72)
        XCTAssertGreaterThanOrEqual(view.contentSize.height,view.bounds.height)
        func hasImage() -> Bool {
            view.visibleCells.contains { cell in
                cell.contentView.subviews.compactMap { $0 as? UIImageView }.first?.image != nil
            }
        }
        for _ in 0..<120 {
            if hasImage() { break }
            try await Task.sleep(nanoseconds:25_000_000)
        }
        XCTAssertTrue(hasImage())
        let first = try XCTUnwrap(gallery.rows.first)
        XCTAssertTrue(first.isPhone)
        view.delegate?.collectionView?(view,didSelectItemAt:IndexPath(item:0,section:0))
        XCTAssertEqual(gallery.selected?.id,first.id)
        gallery.selected = nil
        let last = try XCTUnwrap(gallery.rows.last)
        gallery.anchor = last.id
        for _ in 0..<120 {
            try await Task.sleep(nanoseconds:25_000_000)
            if gallery.anchor == nil { break }
        }
        XCTAssertNil(gallery.anchor)
        XCTAssertTrue(view.indexPathsForVisibleItems.contains { gallery.rows[$0.item].id == last.id })
    }
}

// This URLProtocol owns all requests of the injected session. No user account,
// local photo library or external HTTP endpoint participates in the test.
private final class GridPages: URLProtocol {
    private static let image: Data = {
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        format.opaque = true
        let renderer = UIGraphicsImageRenderer(size:CGSize(width:64,height:64),format:format)
        return renderer.jpegData(withCompressionQuality:0.8) { drawing in
            UIColor.systemTeal.setFill()
            drawing.fill(CGRect(x:0,y:0,width:64,height:64))
        }
    }()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}
    override func startLoading() {
        guard let url = request.url, url.host == "grid.invalid" else {
            client?.urlProtocol(self,didFailWithError:URLError(.badURL))
            return
        }
        let data: Data
        if url.path == "/api/phone" {
            let parameters = URLComponents(url:url,resolvingAgainstBaseURL:false)?.queryItems
            func int(_ key: String) -> Int {
                Int(parameters?.first { $0.name == key }?.value ?? "") ?? 0
            }
            let start = int("offset"), limit = int("limit"), total = 1600
            guard (1...160).contains(limit), (0...total).contains(start) else {
                client?.urlProtocol(self,didFailWithError:URLError(.badURL)); return
            }
            let end = min(start+limit,total)
            let items = (start..<end).map { i in
                ["id":1_000_000_000_000+i,"version":1,"filename":"Фото \(i)","media_kind":"photo"] as [String:Any]
            }
            let body: [String:Any] = ["items":items,"total":total,"files":total,"offset":start,"more":end<total]
            data = (try? JSONSerialization.data(withJSONObject:body)) ?? Data()
        } else {
            data = Self.image
        }
        let response = HTTPURLResponse(url:url,statusCode:200,httpVersion:"HTTP/1.1",headerFields:nil)!
        client?.urlProtocol(self,didReceive:response,cacheStoragePolicy:.notAllowed)
        client?.urlProtocol(self,didLoad:data)
        client?.urlProtocolDidFinishLoading(self)
    }
}
