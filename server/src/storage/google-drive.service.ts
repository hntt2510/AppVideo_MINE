import {
  BadRequestException,
  Injectable,
  Logger,
  UnauthorizedException,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Platform } from '../common/enums';
import axios from 'axios';
import * as crypto from 'crypto';
import { google } from 'googleapis';
import { EncryptionService } from '../common/services/encryption.service';
import { PrismaService } from '../prisma/prisma.service';

export interface ParsedGdriveKey {
  userId?: string;
  fileId: string;
}

@Injectable()
export class GoogleDriveService {
  private readonly logger = new Logger(GoogleDriveService.name);
  private readonly defaultFolderName = 'App_Video_Rendered';
  private static readonly DRIVE_WRITE_SCOPES = new Set([
    'https://www.googleapis.com/auth/drive',
    'https://www.googleapis.com/auth/drive.file',
  ]);

  static hasDriveWriteScope(rawScope?: string | null): boolean {
    if (!rawScope || typeof rawScope !== 'string') {
      return false;
    }
    const scopes = rawScope.trim().split(/\s+/).filter(Boolean);
    return scopes.some((s) => GoogleDriveService.DRIVE_WRITE_SCOPES.has(s));
  }

  static isDriveAuthOrScopeError(err: any): boolean {
    const status = Number(err?.response?.status || err?.status || 0);
    const bodyText =
      typeof err?.response?.data === 'string'
        ? err.response.data
        : JSON.stringify(err?.response?.data || {});
    const combined = `${err?.message || ''} ${bodyText}`.toLowerCase();
    return (
      status === 401 ||
      status === 403 ||
      combined.includes('insufficientpermissions') ||
      combined.includes('insufficient authentication scopes') ||
      combined.includes('permission_denied') ||
      combined.includes('invalid_grant') ||
      combined.includes('invalid credentials')
    );
  }

  private async resolveGrantedScopes(
    accessToken: string,
    reportedScope?: string | null,
  ): Promise<string> {
    const direct = String(reportedScope || '').trim();
    if (direct) {
      return direct;
    }
    try {
      const infoRes = await axios.get('https://oauth2.googleapis.com/tokeninfo', {
        params: { access_token: accessToken },
        timeout: 5000,
      });
      return String(infoRes.data?.scope || '').trim();
    } catch (err: any) {
      this.logger.warn(`Could not inspect Google OAuth tokeninfo scopes: ${err?.message || err}`);
      return '';
    }
  }

  constructor(
    private readonly prisma: PrismaService,
    private readonly configService: ConfigService,
    private readonly encryptionService: EncryptionService,
  ) { }

  static isGdriveStorageKey(storageKey: string): boolean {
    return typeof storageKey === 'string' && storageKey.startsWith('gdrive:');
  }

  static parseStorageKey(storageKey: string): ParsedGdriveKey {
    if (!GoogleDriveService.isGdriveStorageKey(storageKey)) {
      throw new Error(`Not a Google Drive storageKey: ${storageKey}`);
    }
    const rest = storageKey.slice('gdrive:'.length);
    const sep = rest.indexOf(':');
    if (sep > 0) {
      return {
        userId: rest.slice(0, sep),
        fileId: rest.slice(sep + 1),
      };
    }
    return { fileId: rest };
  }

  static buildStorageKey(userId: string, fileId: string): string {
    return `gdrive:${userId}:${fileId}`;
  }

  private async resolveGoogleOAuthApp(userId: string): Promise<{
    clientId: string;
    clientSecret: string;
    redirectUri: string;
  }> {
    const dbCfg = await this.prisma.platformAppConfig.findFirst({
      where: { userId, platform: Platform.YOUTUBE, isActive: true },
      orderBy: { updatedAt: 'desc' },
    });

    const envClientId = this.configService.get<string>('GOOGLE_CLIENT_ID', '').trim();
    const envClientSecret = this.configService.get<string>('GOOGLE_CLIENT_SECRET', '').trim();
    const envRedirectUri = this.configService.get<string>(
      'GOOGLE_OAUTH_REDIRECT_URI',
      'http://localhost:3000/api/social-accounts/youtube/callback',
    ).trim();

    if (dbCfg && dbCfg.isActive && dbCfg.appId && dbCfg.appSecretEncrypted) {
      return {
        clientId: dbCfg.appId,
        clientSecret: this.encryptionService.decrypt(dbCfg.appSecretEncrypted),
        redirectUri: dbCfg.redirectUri || envRedirectUri,
      };
    }

    if (!envClientId || !envClientSecret) {
      throw new BadRequestException(
        'Missing GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET for Google Drive OAuth.',
      );
    }

    return {
      clientId: envClientId,
      clientSecret: envClientSecret,
      redirectUri: envRedirectUri,
    };
  }

  async generateAuthUrl(userId: string, redirectOverride?: string) {
    const creds = await this.resolveGoogleOAuthApp(userId);
    const redirectUri = redirectOverride || creds.redirectUri;
    const state = `gdrive_${crypto.randomBytes(24).toString('hex')}`;

    await this.prisma.oAuthState.create({
      data: {
        state,
        userId,
        platform: Platform.YOUTUBE,
        redirectUri,
        expiresAt: new Date(Date.now() + 15 * 60 * 1000),
      },
    });

    const oauth2Client = new google.auth.OAuth2(
      creds.clientId,
      creds.clientSecret,
      redirectUri,
    );

    const configuredScope = this.configService.get<string>(
      'GOOGLE_DRIVE_SCOPE',
      'https://www.googleapis.com/auth/drive',
    ).trim();
    const scope = GoogleDriveService.DRIVE_WRITE_SCOPES.has(configuredScope)
      ? configuredScope
      : 'https://www.googleapis.com/auth/drive';
    if (configuredScope && scope !== configuredScope) {
      this.logger.warn(
        `Configured GOOGLE_DRIVE_SCOPE '${configuredScope}' lacks write permissions; enforcing '${scope}'.`,
      );
    }

    const url = oauth2Client.generateAuthUrl({
      access_type: 'offline',
      prompt: 'consent',
      scope: [scope, 'https://www.googleapis.com/auth/userinfo.email'],
      state,
    });

    return { url, state };
  }

  async handleOAuthCallback(code: string, state: string) {
    if (!code) {
      throw new BadRequestException('Google authorization code is missing.');
    }
    if (!state || !state.startsWith('gdrive_')) {
      throw new BadRequestException('Invalid Google Drive OAuth state.');
    }

    const record = await this.prisma.oAuthState.findUnique({ where: { state } });
    if (!record) {
      throw new BadRequestException('Invalid or expired Google Drive OAuth state.');
    }
    await this.prisma.oAuthState.delete({ where: { state } });
    if (record.expiresAt < new Date()) {
      throw new BadRequestException('Google Drive OAuth state expired. Please retry.');
    }

    const creds = await this.resolveGoogleOAuthApp(record.userId);
    const redirectUri = record.redirectUri || creds.redirectUri;
    const oauth2Client = new google.auth.OAuth2(
      creds.clientId,
      creds.clientSecret,
      redirectUri,
    );

    const { tokens } = await oauth2Client.getToken(code);
    if (!tokens.access_token) {
      throw new BadRequestException('Google did not return an access token for Drive.');
    }
    const grantedScope = await this.resolveGrantedScopes(
      tokens.access_token,
      (tokens as any)?.scope,
    );
    if (!GoogleDriveService.hasDriveWriteScope(grantedScope)) {
      throw new BadRequestException(
        'Bạn chưa cấp đủ quyền ghi Google Drive trên màn hình xác nhận Google (thiếu quyền Google Drive). Hãy bấm "Kết nối Drive" lại và nhớ tích chọn đầy đủ ô quyền Google Drive.',
      );
    }
    oauth2Client.setCredentials(tokens);

    let email: string | null = null;
    try {
      const oauth2 = google.oauth2({ version: 'v2', auth: oauth2Client });
      const profile = await oauth2.userinfo.get();
      email = profile.data.email || null;
    } catch (err: any) {
      this.logger.warn(`Failed to read Google Drive userinfo email: ${err.message}`);
    }

    const existing = await this.prisma.googleDriveCredential.findUnique({
      where: { userId: record.userId },
    });

    const refreshEncrypted = tokens.refresh_token
      ? this.encryptionService.encrypt(tokens.refresh_token)
      : existing?.refreshTokenEncrypted || null;

    const accessEncrypted = this.encryptionService.encrypt(tokens.access_token);
    const expiresAt = tokens.expiry_date
      ? new Date(tokens.expiry_date)
      : new Date(Date.now() + 55 * 60 * 1000);

    await this.prisma.ensureUserExists?.(record.userId);
    const saved = await this.prisma.googleDriveCredential.upsert({
      where: { userId: record.userId },
      create: {
        userId: record.userId,
        email,
        accessTokenEncrypted: accessEncrypted,
        refreshTokenEncrypted: refreshEncrypted,
        tokenExpiresAt: expiresAt,
      },
      update: {
        ...(email ? { email } : {}),
        accessTokenEncrypted: accessEncrypted,
        refreshTokenEncrypted: refreshEncrypted,
        tokenExpiresAt: expiresAt,
      },
    });

    // Ensure target inventory folder exists immediately (never mask 401/403 permission failures)
    const folder = await this.ensureTargetFolder(record.userId, tokens.access_token).catch(async (err) => {
      if (err instanceof UnauthorizedException || GoogleDriveService.isDriveAuthOrScopeError(err)) {
        await this.prisma.googleDriveCredential
          .updateMany({
            where: { userId: record.userId },
            data: {
              accessTokenEncrypted: '',
              refreshTokenEncrypted: null,
              tokenExpiresAt: null,
            },
          })
          .catch(() => undefined);
        throw new BadRequestException(
          'Token Google Drive không có quyền truy cập/ghi vào thư mục đích (401/403). Hãy kết nối lại Google Drive và tích chọn đầy đủ quyền.',
        );
      }
      this.logger.warn(`Could not pre-create Drive folder: ${err.message}`);
      return null;
    });

    return {
      connected: true,
      email: saved.email,
      folderId: folder?.folderId || saved.folderId,
      folderName: folder?.folderName || saved.folderName || this.defaultFolderName,
    };
  }

  static extractFolderId(raw: string): string {
    const val = String(raw || '').trim();
    if (!val) {
      throw new BadRequestException('Google Drive folderId or URL is required.');
    }
    const urlMatch = val.match(/\/folders\/([A-Za-z0-9_-]{10,})/);
    const extracted = (urlMatch ? urlMatch[1] : val).split(/[?#]/)[0].trim();
    if (/^\d{15,}$/.test(extracted)) {
      throw new BadRequestException(
        'Giá trị này là dãy số Account ID, không phải Google Drive Folder ID (lấy chuỗi sau /folders/ trên URL Drive).',
      );
    }
    if (!/^[A-Za-z0-9_-]{10,128}$/.test(extracted)) {
      throw new BadRequestException('Google Drive Folder ID không hợp lệ.');
    }
    return extracted;
  }

  async setTargetFolder(userId: string, folderIdOrUrl: string, folderName?: string) {
    const folderId = GoogleDriveService.extractFolderId(folderIdOrUrl);
    const cleanName = folderName?.trim() || undefined;
    await this.prisma.ensureUserExists?.(userId);
    await this.prisma.googleDriveCredential.upsert({
      where: { userId },
      create: {
        userId,
        accessTokenEncrypted: '',
        folderId,
        ...(cleanName ? { folderName: cleanName } : {}),
      },
      update: {
        folderId,
        ...(cleanName ? { folderName: cleanName } : {}),
      },
    });
    return this.getStatus(userId);
  }

  async getStatus(userId: string) {
    const cred = await this.prisma.googleDriveCredential.findUnique({
      where: { userId },
    });
    const envRefresh = this.configService.get<string>('GOOGLE_DRIVE_REFRESH_TOKEN', '').trim();
    const envFolder = this.configService.get<string>('GOOGLE_DRIVE_FOLDER_ID', '').trim() || null;
    const hasOAuthToken = Boolean(cred?.accessTokenEncrypted || cred?.refreshTokenEncrypted);

    if (!hasOAuthToken && !envRefresh) {
      return {
        connected: false,
        email: null,
        folderId: cred?.folderId || envFolder,
        folderName: cred?.folderName || this.defaultFolderName,
        hasRefreshToken: false,
        source: null,
      };
    }

    return {
      connected: true,
      email: cred?.email || 'Env Refresh Token',
      folderId: cred?.folderId || envFolder,
      folderName: cred?.folderName || this.defaultFolderName,
      tokenExpiresAt: cred?.tokenExpiresAt || null,
      hasRefreshToken: Boolean(cred?.refreshTokenEncrypted || envRefresh),
      source: hasOAuthToken ? 'DATABASE' : 'ENV',
    };
  }

  async disconnect(userId: string) {
    await this.prisma.googleDriveCredential.deleteMany({ where: { userId } });
    return { success: true, connected: false };
  }

  async getValidAccessToken(userId?: string): Promise<{
    accessToken: string;
    userId?: string;
    folderId?: string | null;
    folderName?: string | null;
    email?: string | null;
  }> {
    let cred = userId
      ? await this.prisma.googleDriveCredential.findUnique({ where: { userId } })
      : await this.prisma.googleDriveCredential.findFirst({ orderBy: { updatedAt: 'desc' } });

    const envRefresh = this.configService.get<string>('GOOGLE_DRIVE_REFRESH_TOKEN', '').trim();
    const hasCredToken = Boolean(cred && (cred.accessTokenEncrypted || cred.refreshTokenEncrypted));
    if (!hasCredToken && !envRefresh) {
      throw new UnauthorizedException(
        'Google Drive chưa được kết nối. Vui lòng kết nối Google Drive trong AutoPub.',
      );
    }

    const effectiveUserId = cred?.userId || userId;
    const nowPlusBuffer = new Date(Date.now() + 5 * 60 * 1000);

    if (
      cred &&
      cred.accessTokenEncrypted &&
      cred.tokenExpiresAt &&
      cred.tokenExpiresAt > nowPlusBuffer
    ) {
      return {
        accessToken: this.encryptionService.decrypt(cred.accessTokenEncrypted),
        userId: cred.userId,
        folderId: cred.folderId,
        folderName: cred.folderName,
        email: cred.email,
      };
    }

    const refreshToken = cred?.refreshTokenEncrypted
      ? this.encryptionService.decrypt(cred.refreshTokenEncrypted)
      : envRefresh;

    if (!refreshToken) {
      throw new UnauthorizedException(
        'Google Drive access token đã hết hạn và thiếu refresh token. Vui lòng kết nối lại Google Drive.',
      );
    }

    const creds = effectiveUserId
      ? await this.resolveGoogleOAuthApp(effectiveUserId)
      : {
        clientId: this.configService.get<string>('GOOGLE_CLIENT_ID', '').trim(),
        clientSecret: this.configService.get<string>('GOOGLE_CLIENT_SECRET', '').trim(),
        redirectUri: '',
      };

    const oauth2Client = new google.auth.OAuth2(creds.clientId, creds.clientSecret);
    oauth2Client.setCredentials({ refresh_token: refreshToken });
    const { credentials } = await oauth2Client.refreshAccessToken();

    if (!credentials.access_token) {
      throw new UnauthorizedException('Không thể làm mới Google Drive token. Hãy kết nối lại.');
    }
    const refreshedScope = String((credentials as any)?.scope || '').trim();
    if (refreshedScope && !GoogleDriveService.hasDriveWriteScope(refreshedScope)) {
      throw new UnauthorizedException(
        'Google Drive token hiện tại bị thiếu quyền ghi Drive (insufficientPermissions). Vui lòng Ngắt kết nối rồi Kết nối lại Google Drive và tích chọn đủ quyền.',
      );
    }

    const newExpires = credentials.expiry_date
      ? new Date(credentials.expiry_date)
      : new Date(Date.now() + 55 * 60 * 1000);

    if (cred) {
      cred = await this.prisma.googleDriveCredential.update({
        where: { id: cred.id },
        data: {
          accessTokenEncrypted: this.encryptionService.encrypt(credentials.access_token),
          tokenExpiresAt: newExpires,
          ...(credentials.refresh_token
            ? { refreshTokenEncrypted: this.encryptionService.encrypt(credentials.refresh_token) }
            : {}),
        },
      });
    }

    return {
      accessToken: credentials.access_token,
      userId: cred?.userId,
      folderId: cred?.folderId,
      folderName: cred?.folderName,
      email: cred?.email,
    };
  }

  async ensureTargetFolder(
    userId: string,
    accessTokenOverride?: string,
  ): Promise<{ folderId: string; folderName: string }> {
    const tokenInfo = accessTokenOverride
      ? { accessToken: accessTokenOverride }
      : await this.getValidAccessToken(userId);

    const cred = await this.prisma.googleDriveCredential.findUnique({ where: { userId } });
    const envFolder = this.configService.get<string>('GOOGLE_DRIVE_FOLDER_ID', '').trim();
    const preferredFolderId = cred?.folderId || envFolder;

    if (preferredFolderId) {
      try {
        const check = await axios.get(
          `https://www.googleapis.com/drive/v3/files/${encodeURIComponent(preferredFolderId)}?fields=id,name,trashed,capabilities(canAddChildren)&supportsAllDrives=true`,
          { headers: { Authorization: `Bearer ${tokenInfo.accessToken}` }, timeout: 10000 },
        );
        if (check.data?.capabilities && check.data.capabilities.canAddChildren === false) {
          throw new BadRequestException(
            `Tài khoản Google Drive không có quyền tải tệp lên thư mục '${preferredFolderId}'. Hãy cấp quyền Editor hoặc chọn thư mục khác.`,
          );
        }
        if (check.data?.id && !check.data?.trashed) {
          return {
            folderId: check.data.id,
            folderName: check.data.name || cred?.folderName || this.defaultFolderName,
          };
        }
      } catch (err: any) {
        if (err instanceof BadRequestException) {
          throw err;
        }
        if (GoogleDriveService.isDriveAuthOrScopeError(err)) {
          throw new UnauthorizedException(
            'Google Drive token bị thiếu quyền ghi Drive hoặc đã hết hạn (401/403). Vui lòng Ngắt kết nối rồi Kết nối lại Google Drive và tích chọn đầy đủ quyền.',
          );
        }
        // Fall through only if preferredFolderId wasn't explicitly pinned, otherwise surface clearer error
        if (cred?.folderId) {
          throw new BadRequestException(
            `Không truy cập được thư mục Google Drive '${cred.folderId}'. Kiểm tra lại Folder ID và quyền Editor.`,
          );
        }
      }
      if (envFolder && !cred?.folderId) {
        return { folderId: envFolder, folderName: this.defaultFolderName };
      }
    }

    // Search existing non-trashed folder by name
    const q = `name = '${this.defaultFolderName}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false`;
    let folderId: string | undefined;
    let folderName: string = this.defaultFolderName;
    try {
      const listRes = await axios.get(
        `https://www.googleapis.com/drive/v3/files?q=${encodeURIComponent(q)}&fields=files(id,name)&pageSize=5`,
        { headers: { Authorization: `Bearer ${tokenInfo.accessToken}` }, timeout: 10000 },
      );

      folderId = listRes.data?.files?.[0]?.id;
      folderName = listRes.data?.files?.[0]?.name || this.defaultFolderName;

      if (!folderId) {
        const createRes = await axios.post(
          'https://www.googleapis.com/drive/v3/files?fields=id,name',
          {
            name: this.defaultFolderName,
            mimeType: 'application/vnd.google-apps.folder',
          },
          { headers: { Authorization: `Bearer ${tokenInfo.accessToken}` }, timeout: 10000 },
        );
        folderId = createRes.data?.id;
        folderName = createRes.data?.name || this.defaultFolderName;
      }
    } catch (err: any) {
      if (GoogleDriveService.isDriveAuthOrScopeError(err)) {
        throw new UnauthorizedException(
          'Google Drive token bị thiếu quyền ghi Drive hoặc đã hết hạn (401/403). Vui lòng Ngắt kết nối rồi Kết nối lại Google Drive và tích chọn đầy đủ quyền.',
        );
      }
      throw err;
    }

    if (!folderId) {
      throw new Error('Could not resolve or create Google Drive inventory folder.');
    }

    if (cred) {
      await this.prisma.googleDriveCredential.update({
        where: { userId },
        data: { folderId, folderName },
      });
    }

    return { folderId, folderName };
  }

  async getUploadTarget(userId: string) {
    const tokenInfo = await this.getValidAccessToken(userId);
    const folder = await this.ensureTargetFolder(userId, tokenInfo.accessToken);
    return {
      accessToken: tokenInfo.accessToken,
      folderId: folder.folderId,
      folderName: folder.folderName,
      email: tokenInfo.email || null,
    };
  }

  async getFileMetadata(fileId: string, userId?: string): Promise<{
    id: string;
    name: string;
    mimeType: string;
    size: number;
    md5Checksum?: string;
  }> {
    const { accessToken } = await this.getValidAccessToken(userId);
    const res = await axios.get(
      `https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}?fields=id,name,mimeType,size,md5Checksum,trashed&supportsAllDrives=true`,
      { headers: { Authorization: `Bearer ${accessToken}` }, timeout: 15000 },
    );
    if (!res.data?.id || res.data?.trashed) {
      throw new BadRequestException(`Google Drive file '${fileId}' not found or trashed.`);
    }
    return {
      id: res.data.id,
      name: res.data.name || 'video.mp4',
      mimeType: res.data.mimeType || 'video/mp4',
      size: Number(res.data.size || 0),
      md5Checksum: res.data.md5Checksum,
    };
  }

  async downloadFileBuffer(fileId: string, userId?: string): Promise<Buffer> {
    const { accessToken } = await this.getValidAccessToken(userId);
    const res = await axios.get(
      `https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}?alt=media&supportsAllDrives=true`,
      {
        headers: { Authorization: `Bearer ${accessToken}` },
        responseType: 'arraybuffer',
        timeout: 180000,
        maxContentLength: Infinity,
        maxBodyLength: Infinity,
      },
    );
    return Buffer.from(res.data);
  }

  async getFileStream(fileId: string, rangeHeader?: string, userId?: string) {
    const { accessToken } = await this.getValidAccessToken(userId);
    const headers: Record<string, string> = {
      Authorization: `Bearer ${accessToken}`,
    };
    if (rangeHeader) {
      headers['Range'] = rangeHeader;
    }

    const res = await axios.get(
      `https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}?alt=media&supportsAllDrives=true`,
      {
        headers,
        responseType: 'stream',
        timeout: 180000,
        validateStatus: (s) => s >= 200 && s < 300,
      },
    );

    return {
      stream: res.data,
      statusCode: res.status,
      contentType: String(res.headers['content-type'] || 'video/mp4'),
      contentLength: res.headers['content-length'] ? String(res.headers['content-length']) : undefined,
      contentRange: res.headers['content-range'] ? String(res.headers['content-range']) : undefined,
      acceptRanges: String(res.headers['accept-ranges'] || 'bytes'),
    };
  }

  async deleteFile(fileId: string, userId?: string): Promise<void> {
    try {
      const { accessToken } = await this.getValidAccessToken(userId);
      await axios.patch(
        `https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}?supportsAllDrives=true`,
        { trashed: true },
        { headers: { Authorization: `Bearer ${accessToken}` }, timeout: 15000 },
      );
    } catch (err: any) {
      this.logger.warn(`Failed to trash Drive file ${fileId}: ${err.message}`);
    }
  }
}
