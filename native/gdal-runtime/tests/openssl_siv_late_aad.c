#include <openssl/evp.h>
#include <stdio.h>

int main(void)
{
    unsigned char key[32] = {0};
    unsigned char aad[] = "aad";
    unsigned char input[] = "message";
    unsigned char output[sizeof(input) + EVP_MAX_BLOCK_LENGTH];
    int length, result = 1;
    EVP_CIPHER *cipher = EVP_CIPHER_fetch(NULL, "AES-128-SIV", NULL);
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();

    if (cipher == NULL || ctx == NULL
        || !EVP_EncryptInit_ex2(ctx, cipher, key, NULL, NULL)
        || !EVP_EncryptUpdate(ctx, NULL, &length, aad, sizeof(aad))
        || !EVP_EncryptUpdate(ctx, output, &length, input, sizeof(input))
        || EVP_EncryptUpdate(ctx, NULL, &length, aad, sizeof(aad)) != 0)
        goto out;
    result = 0;
out:
    if (result != 0)
        fprintf(stderr, "AES-SIV accepted late AAD or setup failed\n");
    EVP_CIPHER_CTX_free(ctx);
    EVP_CIPHER_free(cipher);
    return result;
}
