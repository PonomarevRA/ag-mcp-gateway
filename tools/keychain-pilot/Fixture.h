#import <Foundation/Foundation.h>
#import <Security/Security.h>

// This contract addresses exactly one synthetic item in an explicitly supplied test file.
static NSString *const FixtureName = @"gateway-pilot.keychain";
static NSString *const FixtureService = @"local.ag-mcp-gateway.keychain-pilot";
static NSString *const FixtureAccount = @"token/synthetic";
static NSString *const FixtureValue = @"gateway-keychain-pilot-synthetic-token";

@protocol GatewayKeychainPilot
- (void)readFixtureWithReply:(void (^)(NSData *value, int32_t status, int32_t helperPID))reply;
@end

/// Read only the fixture item and always release the native password buffer.
static inline OSStatus ReadFixture(NSString *path, NSData **value) {
    SecKeychainRef keychain = NULL;
    OSStatus status = SecKeychainOpen(path.fileSystemRepresentation, &keychain);
    if (status != errSecSuccess) {
        return status;
    }
    const char *service = FixtureService.UTF8String;
    const char *account = FixtureAccount.UTF8String;
    UInt32 length = 0;
    void *password = NULL;
    status = SecKeychainFindGenericPassword(keychain, (UInt32)strlen(service), service,
                                            (UInt32)strlen(account), account, &length, &password, NULL);
    if (status == errSecSuccess) {
        *value = [NSData dataWithBytes:password length:length];
    }
    if (password != NULL) {
        SecKeychainItemFreeContent(NULL, password);
    }
    CFRelease(keychain);
    return status;
}

/// Restrict code requirements to the actual pilot cdhash format.
static inline NSString *RequirementForHash(NSString *hash) {
    NSCharacterSet *hex = [NSCharacterSet characterSetWithCharactersInString:@"0123456789abcdef"];
    if (hash.length != 40 || [hash rangeOfCharacterFromSet:hex.invertedSet].location != NSNotFound) {
        return nil;
    }
    return [NSString stringWithFormat:@"cdhash H\"%@\"", hash];
}
