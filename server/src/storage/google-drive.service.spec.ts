import { BadRequestException, UnauthorizedException } from '@nestjs/common';
import axios from 'axios';
import { google } from 'googleapis';
import { GoogleDriveService } from './google-drive.service';
import { StorageService } from './storage.service';
import { ConfigService } from '@nestjs/config';

describe('GoogleDriveService & StorageService Drive integration', () => {
  it('parses and builds gdrive storage keys cleanly', () => {
    expect(GoogleDriveService.isGdriveStorageKey('gdrive:user-1:file-abc')).toBe(true);
    expect(GoogleDriveService.isGdriveStorageKey('media/user-1/a.mp4')).toBe(false);

    expect(GoogleDriveService.buildStorageKey('user-1', 'file-abc')).toBe('gdrive:user-1:file-abc');
    expect(GoogleDriveService.parseStorageKey('gdrive:user-1:file-abc')).toEqual({
      userId: 'user-1',
      fileId: 'file-abc',
    });
    expect(GoogleDriveService.parseStorageKey('gdrive:file-only')).toEqual({
      fileId: 'file-only',
    });
  });

  it('extracts folderId from Drive URLs and rejects numeric account IDs', () => {
    expect(
      GoogleDriveService.extractFolderId(
        'https://drive.google.com/drive/folders/1F5m2t3uPxSlicE8PQW70xjf7FSC6345g?usp=sharing',
      ),
    ).toBe('1F5m2t3uPxSlicE8PQW70xjf7FSC6345g');
    expect(GoogleDriveService.extractFolderId('1F5m2t3uPxSlicE8PQW70xjf7FSC6345g')).toBe(
      '1F5m2t3uPxSlicE8PQW70xjf7FSC6345g',
    );
    expect(() => GoogleDriveService.extractFolderId('111095822767707137894')).toThrow();
  });

  it('signs and verifies public media proxy URLs for gdrive keys', async () => {
    const mockConfig = {
      get: (key: string, def?: any) => {
        const map: Record<string, any> = {
          RAILWAY_PUBLIC_DOMAIN: 'appvideo-test.up.railway.app',
          JWT_SECRET: 'unit_test_secret_32_chars_minimum',
          S3_ENDPOINT: 'http://localhost:9000',
          S3_BUCKET_NAME: 'social-media-assets',
        };
        return map[key] ?? def;
      },
    } as unknown as ConfigService;

    const mockDrive = {
      downloadFileBuffer: jest.fn().mockResolvedValue(Buffer.from('drive-mp4-bytes')),
      deleteFile: jest.fn().mockResolvedValue(undefined),
    } as unknown as GoogleDriveService;

    const storage = new StorageService(mockConfig, mockDrive);

    const url = storage.getPublicUrl('gdrive:u1:drv-999');
    expect(url).toMatch(/^https:\/\/appvideo-test\.up\.railway\.app\/api\/media\/public\/[^/]+$/);

    const token = url.split('/api/media/public/')[1];
    expect(storage.verifyPublicMediaToken(token)).toEqual({ storageKey: 'gdrive:u1:drv-999' });
    expect(() => storage.verifyPublicMediaToken(token + 'tampered')).toThrow();

    const buf = await storage.getFileBuffer('gdrive:u1:drv-999');
    expect(buf.toString()).toBe('drive-mp4-bytes');
    expect(mockDrive.downloadFileBuffer).toHaveBeenCalledWith('drv-999', 'u1');

    await storage.deleteFile('gdrive:u1:drv-999');
    expect(mockDrive.deleteFile).toHaveBeenCalledWith('drv-999', 'u1');
  });

  it('validates Google Drive write scopes accurately', () => {
    expect(GoogleDriveService.hasDriveWriteScope('https://www.googleapis.com/auth/drive')).toBe(true);
    expect(GoogleDriveService.hasDriveWriteScope('email https://www.googleapis.com/auth/drive.file openid')).toBe(true);
    expect(GoogleDriveService.hasDriveWriteScope('https://www.googleapis.com/auth/drive.readonly email')).toBe(false);
    expect(GoogleDriveService.hasDriveWriteScope('email openid https://www.googleapis.com/auth/userinfo.email')).toBe(false);
    expect(GoogleDriveService.hasDriveWriteScope('')).toBe(false);
  });

  it('rejects OAuth callback without Drive write scope before saving credentials', async () => {
    const mockPrisma: any = {
      oAuthState: {
        findUnique: jest.fn().mockResolvedValue({
          state: 'gdrive_state_1',
          userId: 'user-1',
          redirectUri: 'http://localhost:3000/cb',
          expiresAt: new Date(Date.now() + 60000),
        }),
        delete: jest.fn().mockResolvedValue({}),
      },
      platformAppConfig: { findFirst: jest.fn().mockResolvedValue(null) },
      googleDriveCredential: {
        findUnique: jest.fn().mockResolvedValue(null),
        upsert: jest.fn(),
      },
    };
    const mockConfig = {
      get: (key: string, def = '') =>
        ({
          GOOGLE_CLIENT_ID: 'cid',
          GOOGLE_CLIENT_SECRET: 'csec',
          GOOGLE_OAUTH_REDIRECT_URI: 'http://localhost:3000/cb',
        }[key] ?? def),
    } as unknown as ConfigService;
    const mockEnc: any = {
      encrypt: jest.fn((v: string) => `enc:${v}`),
      decrypt: jest.fn((v: string) => v),
    };

    const getTokenSpy = jest.fn().mockResolvedValue({
      tokens: {
        access_token: 'ya29.scopeless',
        scope: 'openid email https://www.googleapis.com/auth/userinfo.email',
      },
    });
    const oauthSpy = jest.spyOn(google.auth, 'OAuth2').mockImplementation(
      () =>
        ({
          getToken: getTokenSpy,
          setCredentials: jest.fn(),
        }) as any,
    );

    const svc = new GoogleDriveService(mockPrisma, mockConfig, mockEnc);
    await expect(svc.handleOAuthCallback('code-1', 'gdrive_state_1')).rejects.toThrow(BadRequestException);
    expect(mockPrisma.googleDriveCredential.upsert).not.toHaveBeenCalled();

    oauthSpy.mockRestore();
  });

  it('throws UnauthorizedException instead of falling back when ensureTargetFolder hits 403 insufficientPermissions', async () => {
    const mockPrisma: any = {
      googleDriveCredential: {
        findUnique: jest.fn().mockResolvedValue(null),
      },
    };
    const mockConfig = {
      get: (key: string, def = '') =>
        ({
          GOOGLE_DRIVE_FOLDER_ID: 'env-folder-123',
        }[key] ?? def),
    } as unknown as ConfigService;
    const mockEnc: any = { encrypt: jest.fn(), decrypt: jest.fn() };

    const axiosSpy = jest.spyOn(axios, 'get').mockRejectedValue({
      response: {
        status: 403,
        data: { error: { status: 'PERMISSION_DENIED', message: 'Request had insufficient authentication scopes.' } },
      },
      message: 'Request failed with status code 403',
    });

    const svc = new GoogleDriveService(mockPrisma, mockConfig, mockEnc);
    await expect(svc.ensureTargetFolder('user-1', 'ya29.scopeless')).rejects.toThrow(UnauthorizedException);

    axiosSpy.mockRestore();
  });
});
