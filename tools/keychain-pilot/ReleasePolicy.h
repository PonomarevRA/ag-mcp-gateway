#import "Fixture.h"
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

// The binary envelope is a domain tag, one lowercase cdhash and an ECDSA DER signature.
static const char PolicyPrefix[] = "ag-mcp-gateway:keychain-pilot:v1\n";

/// Snapshot a bounded regular file so verification uses the same bytes as parsing.
static inline NSData *ReadReleasePolicy(NSString *path) {
    int fd = open(path.fileSystemRepresentation, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        return nil;
    }
    struct stat info;
    unsigned char bytes[257];
    ssize_t length = -1;
    if (fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && info.st_size > 0 && info.st_size <= 256) {
        length = read(fd, bytes, sizeof(bytes));
    }
    close(fd);
    return length > 0 && length <= 256 ? [NSData dataWithBytes:bytes length:(NSUInteger)length] : nil;
}

/// Verify the release authority's signature before converting a manifest hash to an XPC requirement.
static inline NSString *SignedClientRequirement(NSString *path, SecKeyRef authority) {
    NSData *policy = ReadReleasePolicy(path);
    const NSUInteger prefixLength = sizeof(PolicyPrefix) - 1;
    const NSUInteger payloadLength = prefixLength + 41;
    if (policy.length <= payloadLength) {
        return nil;
    }
    const unsigned char *bytes = policy.bytes;
    if (memcmp(bytes, PolicyPrefix, prefixLength) != 0 || bytes[payloadLength - 1] != '\n') {
        return nil;
    }
    NSData *payload = [policy subdataWithRange:NSMakeRange(0, payloadLength)];
    NSData *signature = [policy subdataWithRange:NSMakeRange(payloadLength, policy.length - payloadLength)];
    if (!SecKeyVerifySignature(authority, kSecKeyAlgorithmECDSASignatureMessageX962SHA256,
                               (__bridge CFDataRef)payload, (__bridge CFDataRef)signature, NULL)) {
        return nil;
    }
    NSString *hash = [[NSString alloc] initWithBytes:bytes + prefixLength
                                             length:40 encoding:NSASCIIStringEncoding];
    return RequirementForHash(hash);
}
