#import <AppKit/AppKit.h>
#import <Accelerate/Accelerate.h>
#import <CoreServices/CoreServices.h>
#import <ImageIO/ImageIO.h>
#import <fcntl.h>
#import <sys/stat.h>
#import <unistd.h>
#import <zlib.h>

static int failure(const char *message) {
    fprintf(stderr, "album-helper: %s\n", message);
    return 2;
}

static NSPasteboard *clipboard(void) {
    const char *name = getenv("ALBUM_TEST_PASTEBOARD");
    if (!name) return NSPasteboard.generalPasteboard;
    NSString *test = [NSString stringWithUTF8String:name];
    NSArray *reserved = @[NSPasteboardNameGeneral, NSPasteboardNameFind, NSPasteboardNameFont,
                          NSPasteboardNameRuler, NSPasteboardNameDrag, @"com.apple.pasteboard.clipboard"];
    if (!test.length || [reserved containsObject:test]) return nil;
    return [NSPasteboard pasteboardWithName:test];
}

// Keep the original PNG only for simple, complete screenshots. ImageIO may
// tolerate bad CRCs and trailing bytes. Reject those before trusting a PNG;
// route EXIF, text, profiles, APNG and unknown extensions through the pixel path.
typedef enum { BadPNG, PlainPNG, ReencodePNG } PNGPolicy;
static PNGPolicy pngPolicy(NSData *data) {
    const uint8_t *bytes = data.bytes;
    if (data.length < 33 || memcmp(bytes, "\x89PNG\r\n\x1a\n", 8)) return BadPNG;
    BOOL seenData = NO;
    PNGPolicy policy = PlainPNG;
    for (size_t pos = 8; data.length - pos >= 12;) {
        const uint32_t length = OSReadBigInt32(bytes, pos);
        if (length > data.length - pos - 12) return BadPNG;
        const uint8_t *tag = bytes + pos + 4;
        if (crc32(0, tag, length + 4) != OSReadBigInt32(tag, length + 4)) return BadPNG;
        if (pos == 8) {
            if (memcmp(tag, "IHDR", 4) || length != 13) return BadPNG;
        } else if (!memcmp(tag, "IDAT", 4)) {
            seenData = YES;
        } else if (!memcmp(tag, "IEND", 4)) {
            return seenData && length == 0 && pos + 12 == data.length ? policy : BadPNG;
        } else if (!((!memcmp(tag, "sRGB", 4) && length == 1) ||
                     (!memcmp(tag, "gAMA", 4) && length == 4) ||
                     (!memcmp(tag, "cHRM", 4) && length == 32) ||
                     (!memcmp(tag, "pHYs", 4) && length == 9) ||
                     (!memcmp(tag, "sBIT", 4) && length <= 4))) {
            policy = ReencodePNG;
        }
        pos += 12 + length;
    }
    return BadPNG;
}

// ImageIO can report Complete even for an invalid IDAT stream. For Android's
// 8-bit RGB(A) screenshots validate the whole zlib stream, row lengths and
// filter bytes in bounded scratch space without making a second bitmap.
// Call only after pngPolicy has validated the chunk boundaries and CRCs.
static BOOL validScanlines(NSData *data, size_t rowBytes, size_t height) {
    const uint8_t *bytes = data.bytes;
    z_stream stream = {0};
    if (inflateInit(&stream) != Z_OK) return NO;
    uint8_t scratch[65536];
    size_t total = 0, nextFilter = 0;
    int status = Z_OK;
    BOOL valid = NO;
    for (size_t pos = 8; pos < data.length;) {
        uint32_t length = OSReadBigInt32(bytes, pos);
        const uint8_t *tag = bytes + pos + 4;
        pos += 12 + length;
        if (memcmp(tag, "IDAT", 4)) continue;
        stream.next_in = (Bytef *)(tag + 4);
        stream.avail_in = length;
        while (stream.avail_in) {
            if (status == Z_STREAM_END) goto done;
            stream.next_out = scratch;
            stream.avail_out = sizeof(scratch);
            status = inflate(&stream, Z_NO_FLUSH);
            if (status != Z_OK && status != Z_STREAM_END) goto done;
            size_t end = total + sizeof(scratch) - stream.avail_out;
            if (end > rowBytes * height) goto done;
            while (nextFilter < end) {
                if (scratch[nextFilter - total] > 4) goto done;
                nextFilter += rowBytes;
            }
            total = end;
        }
    }
    valid = status == Z_STREAM_END && total == rowBytes * height;
done:
    inflateEnd(&stream);
    return valid;
}

// A decoded 5 MP camera JPEG is already in memory. A local pasteboard does
// not need network compression: skip entropy coding and emit a standard,
// metadata-free lossless RGB PNG with stored DEFLATE blocks (at most 19 MiB).
static size_t finishChunk(uint8_t *chunk, const char *type, size_t length) {
    OSWriteBigInt32(chunk, 0, (uint32_t)length);
    memcpy(chunk + 4, type, 4);
    OSWriteBigInt32(chunk, 8 + length, (uint32_t)crc32(0, chunk + 4, (uInt)length + 4));
    return length + 12;
}

static NSData *cameraPNG(CGImageRef image) {
    size_t w = CGImageGetWidth(image), h = CGImageGetHeight(image);
    if (!w || !h || w > 2560 || h > 2560) return nil;
    CGColorSpaceRef srgb = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef ctx = CGBitmapContextCreate(NULL, w, h, 8, 0, srgb,
        (CGBitmapInfo)kCGImageAlphaNoneSkipLast | kCGBitmapByteOrder32Big);
    CGColorSpaceRelease(srgb);
    if (!ctx) return nil;
    CGContextSetBlendMode(ctx, kCGBlendModeCopy);
    CGContextDrawImage(ctx, CGRectMake(0, 0, w, h), image);
    vImage_Buffer rgba = {CGBitmapContextGetData(ctx), h, w, CGBitmapContextGetBytesPerRow(ctx)};
    // The first byte of each PNG row stays 0 (filter None).
    size_t stride = 3 * w + 1;
    NSMutableData *rows = [NSMutableData dataWithLength:stride * h];
    vImage_Buffer rgb = {(uint8_t *)rows.mutableBytes + 1, h, w, stride};
    vImage_Error result = vImageConvert_RGBA8888toRGB888(&rgba, &rgb, kvImageNoFlags);
    CGContextRelease(ctx);
    if (result != kvImageNoError) return nil;

    uLongf capacity = compressBound(rows.length);
    NSMutableData *png = [NSMutableData dataWithLength:8 + 25 + 13 + 12 + capacity + 12];
    uint8_t *bytes = png.mutableBytes;
    memcpy(bytes, "\x89PNG\r\n\x1a\n", 8);
    uint8_t *p = bytes + 8;
    OSWriteBigInt32(p, 8, (uint32_t)w);
    OSWriteBigInt32(p, 12, (uint32_t)h);
    p[16] = 8;  // 8 bits/channel
    p[17] = 2;  // RGB
    p += finishChunk(p, "IHDR", 13);
    p += finishChunk(p, "sRGB", 1);
    if (compress2(p + 8, &capacity, rows.bytes, rows.length, Z_NO_COMPRESSION) != Z_OK) return nil;
    p += finishChunk(p, "IDAT", capacity);
    p += finishChunk(p, "IEND", 0);
    png.length = p - bytes;
    return png;
}

static NSData *convert(CGImageSourceRef source, NSData *screenshot) {
    size_t index = CGImageSourceGetPrimaryImageIndex(source);
    size_t limit = 8192, width = 0, height = 0;
    if (screenshot) {
        NSDictionary *info = CFBridgingRelease(CGImageSourceCopyPropertiesAtIndex(source, index, NULL));
        width = [info[(id)kCGImagePropertyPixelWidth] unsignedLongValue];
        height = [info[(id)kCGImagePropertyPixelHeight] unsignedLongValue];
        if (!width || !height || width > (64ULL << 20) / height) return nil;
        limit = MAX(width, height);
        if (CGImageSourceGetType(source) && CFEqual(CGImageSourceGetType(source), CFSTR("public.png"))) {
            PNGPolicy policy = pngPolicy(screenshot);
            if (policy == BadPNG) return nil;
            const uint8_t *bytes = screenshot.bytes;
            if (bytes[24] == 8 && (bytes[25] == 2 || bytes[25] == 6) &&
                bytes[26] == 0 && bytes[27] == 0 && bytes[28] == 0) {
                if (!validScanlines(screenshot, width * (bytes[25] == 2 ? 3 : 4) + 1, height)) return nil;
                if (policy == PlainPNG && [info[(id)kCGImagePropertyOrientation] intValue] <= 1)
                    return screenshot;
            }
        }
    }
    // Render the primary image, never a preview, and apply EXIF orientation.
    // Keep legacy copy bounds; camera images arrive scaled from Android.
    NSDictionary *options = @{
        (id)kCGImageSourceCreateThumbnailFromImageAlways: @YES,
        (id)kCGImageSourceCreateThumbnailWithTransform: @YES,
        (id)kCGImageSourceThumbnailMaxPixelSize: @(limit),
    };
    CGImageRef image = CGImageSourceCreateThumbnailAtIndex(source, index, (__bridge CFDictionaryRef)options);
    if (!image) return nil;
    if (screenshot && (CGImageGetWidth(image) * CGImageGetHeight(image) != width * height ||
                       CGImageSourceGetStatusAtIndex(source, index) != kCGImageStatusComplete)) {
        CGImageRelease(image);
        return nil;
    }

    if (!screenshot && CGImageSourceGetType(source) &&
        CFEqual(CGImageSourceGetType(source), CFSTR("public.jpeg")) &&
        CGImageGetWidth(image) <= 2560 && CGImageGetHeight(image) <= 2560) {
        NSDictionary *info = CFBridgingRelease(CGImageSourceCopyPropertiesAtIndex(source, index, NULL));
        if (!info[(id)kCGImagePropertyExifDictionary] &&
            [info[(id)kCGImagePropertyOrientation] intValue] <= 1 &&
            CGImageSourceGetStatusAtIndex(source, index) == kCGImageStatusComplete) {
            NSData *fast = cameraPNG(image);
            if (fast) {
                CGImageRelease(image);
                return fast;
            }
        }
    }
    // Encode from pixels instead of copying the file's metadata (GPS, EXIF, etc.).
    NSMutableData *png = [NSMutableData data];
    CGImageDestinationRef dest = CGImageDestinationCreateWithData(
        (__bridge CFMutableDataRef)png, CFSTR("public.png"), 1, NULL);
    // A single horizontal filter avoids per-row adaptive trials on photos.
    NSDictionary *settings = @{(id)kCGImagePropertyPNGDictionary:
        @{(id)kCGImagePropertyPNGCompressionFilter: @(IMAGEIO_PNG_FILTER_SUB)}};
    if (dest) CGImageDestinationAddImage(dest, image, (__bridge CFDictionaryRef)settings);
    CGImageRelease(image);
    BOOL ok = dest && CGImageDestinationFinalize(dest);
    if (dest) CFRelease(dest);
    return ok ? png : nil;
}

static NSData *imagePNG(NSURL *file, BOOL screenshot) {
    NSData *input = nil;
    CGImageSourceRef source;
    if (screenshot) {
        NSNumber *size;
        if (![file getResourceValue:&size forKey:NSURLFileSizeKey error:NULL] ||
            size.unsignedLongLongValue > (256ULL << 20)) return nil;
        input = [NSData dataWithContentsOfURL:file];
        if (!input.length) return nil;
        source = CGImageSourceCreateWithData((__bridge CFDataRef)input, NULL);
    } else {
        source = CGImageSourceCreateWithURL((__bridge CFURLRef)file, NULL);
    }
    if (!source) return nil;
    NSData *png = convert(source, input);
    CFRelease(source);
    return png;
}

// The caller atomically replaces this small file whenever a newer event wins.
static BOOL currentGeneration(const char *marker, const char *token) {
    if (!marker) return YES;
    char bytes[1025];
    size_t length = strlen(token);
    if (!length || length >= sizeof(bytes)) return NO;
    int fd = open(marker, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return NO;
    struct stat st;
    BOOL matches = !fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_uid == geteuid() &&
        read(fd, bytes, sizeof(bytes)) == (ssize_t)length && !memcmp(bytes, token, length);
    close(fd);
    return matches;
}

static int copyImage(NSPasteboard *board, NSURL *file, BOOL screenshot, const char *expectedCount,
                     const char *marker, const char *token) {
    char *end;
    errno = 0;
    long expected = strtol(expectedCount, &end, 10);
    if (*expectedCount < '0' || *expectedCount > '9' || *end || errno || expected < 0)
        return failure("invalid expected pasteboard count");
    if (!currentGeneration(marker, token) || board.changeCount != expected) return 3;

    NSData *png = imagePNG(file, screenshot);
    NSPasteboardItem *item = [NSPasteboardItem new];
    if (!png.length || ![item setData:png forType:NSPasteboardTypePNG])
        return failure("cannot convert image to PNG");

    // AppKit has no atomic compare-and-write. Check again after all slow work,
    // immediately before clearing; never try to restore or retry over newer data.
    if (!currentGeneration(marker, token) || board.changeCount != expected) return 3;
    [board prepareForNewContentsWithOptions:NSPasteboardContentsCurrentHostOnly];
    if (![board writeObjects:@[item]]) return failure("pasteboard write failed");
    return 0;
}

// macOS 27 still exposes the Finder/Open-panel Favorites list via CoreServices.
// Keep the deprecated API here, and verify the visible state after each change.
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
static int findFavorite(LSSharedFileListRef list, NSURL *folder, id *matched) {
    NSArray *snapshot = CFBridgingRelease(LSSharedFileListCopySnapshot(list, NULL));
    if (!snapshot) return failure("cannot read Finder favorites");
    for (id object in snapshot) {
        LSSharedFileListItemRef item = (__bridge LSSharedFileListItemRef)object;
        NSURL *url = CFBridgingRelease(LSSharedFileListItemCopyResolvedURL(item,
            kLSSharedFileListNoUserInteraction | kLSSharedFileListDoNotMountVolumes, NULL));
        // Never match by display name: several unrelated folders may have the same name.
        if (!url.isFileURL || ![url.standardizedURL.path isEqualToString:folder.path]) continue;
        NSNumber *hidden = CFBridgingRelease(LSSharedFileListItemCopyProperty(item, kLSSharedFileListItemHidden));
        if (!hidden.boolValue) {
            if (matched) *matched = object;
            return 0;
        }
    }
    return 1;
}

static int favoriteOperation(LSSharedFileListRef list, NSURL *folder, NSString *command) {
    id match = nil;
    int state = findFavorite(list, folder, &match);
    if (state == 2 || [command isEqualToString:@"check-favorite"]) return state;
    BOOL add = [command isEqualToString:@"favorite"];
    if (add == (match != nil)) return 0;
    if (add) {
        NSDictionary *properties = @{(__bridge id)kLSSharedFileListItemHidden: @NO};
        LSSharedFileListItemRef inserted = LSSharedFileListInsertItemURL(list, kLSSharedFileListItemLast,
            (__bridge CFStringRef)folder.lastPathComponent, NULL, (__bridge CFURLRef)folder,
            (__bridge CFDictionaryRef)properties, NULL);
        if (!inserted) return failure("cannot add Finder favorite");
        CFRelease(inserted);
    } else if (LSSharedFileListItemRemove(list, (__bridge LSSharedFileListItemRef)match) != noErr) {
        return failure("cannot remove Finder favorite");
    }
    state = findFavorite(list, folder, NULL);
    if (state == 2) return state;
    return state == (add ? 0 : 1) ? 0 : failure("Finder did not confirm favorites change");
}

static int favorite(NSURL *folder, NSString *command) {
    BOOL directory = NO;
    if (![NSFileManager.defaultManager fileExistsAtPath:folder.path isDirectory:&directory] || !directory)
        return failure("expected an existing folder");
    LSSharedFileListRef list = LSSharedFileListCreate(NULL, kLSSharedFileListFavoriteItems, NULL);
    if (!list) return failure("Finder favorites unavailable");
    int result = favoriteOperation(list, folder.standardizedURL, command);
    CFRelease(list);
    return result;
}
#pragma clang diagnostic pop

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *command = argc > 1 ? @(argv[1]) : nil;
        BOOL count = argc == 2 && [command isEqualToString:@"count"];
        BOOL screenshot = [command isEqualToString:@"screenshot"];
        if (count || ((argc == 4 || argc == 6) && (screenshot || [command isEqualToString:@"copy"]) && *argv[2])) {
            NSPasteboard *board = clipboard();
            if (!board) return failure("invalid pasteboard");
            if (!count) return copyImage(board, [NSURL fileURLWithPath:@(argv[2])], screenshot, argv[3],
                                         argc == 6 ? argv[4] : NULL, argc == 6 ? argv[5] : NULL);
            printf("%ld\n", (long)board.changeCount);
            return 0;
        }
        if (argc == 3 && *argv[2] && [@[@"favorite", @"unfavorite", @"check-favorite"] containsObject:command])
            return favorite([NSURL fileURLWithPath:@(argv[2]) isDirectory:YES], command);
        return failure("usage: album-helper count | {copy|screenshot} FILE EXPECTED_COUNT [MARKER TOKEN] | "
                       "{favorite|unfavorite|check-favorite} FOLDER");
    }
}
