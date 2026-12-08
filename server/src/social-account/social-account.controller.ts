import {
  Controller,
  Get,
  Delete,
  Patch,
  Post,
  Body,
  Param,
  Query,
  Res,
  Headers,
  HttpStatus,
  Optional,
} from '@nestjs/common';
import { ApiTags, ApiOperation, ApiResponse } from '@nestjs/swagger';
import { Response } from 'express';
import { ConfigService } from '@nestjs/config';
import { SocialAccountService } from './social-account.service';
import { GoogleDriveService } from '../storage/google-drive.service';
import { DEFAULT_USER_ID } from '../common/constants';

@ApiTags('Social Accounts')
@Controller('social-accounts')
export class SocialAccountController {
  constructor(
    private readonly socialAccountService: SocialAccountService,
    private readonly configService: ConfigService,
    @Optional() private readonly googleDriveService?: GoogleDriveService,
  ) {}

  @Get()
  @ApiOperation({ summary: 'List all connected social accounts' })
  async getAccounts(@Headers('x-user-id') userIdHeader?: string) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.getAccounts(userId);
  }

  @Get(':id')
  @ApiOperation({ summary: 'Get details of a specific social account' })
  async getAccountById(
    @Param('id') id: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.getAccountById(userId, id);
  }

  @Get('facebook/connect')
  @ApiOperation({ summary: 'Initiate Facebook OAuth flow' })
  async connectFacebook(
    @Query('redirect') redirectOverride?: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.generateFacebookAuthUrl(userId, redirectOverride);
  }

  @Get('facebook/callback')
  @ApiOperation({ summary: 'Meta OAuth callback handler' })
  async facebookCallback(
    @Query('code') code: string,
    @Query('state') state: string,
    @Res() res: Response,
  ) {
    const frontendUrl = this.configService.get<string>('FRONTEND_URL', 'http://localhost:5000');
    try {
      await this.socialAccountService.handleFacebookCallback(code, state);
      return res.redirect(`${frontendUrl}/accounts?status=success&platform=facebook`);
    } catch (err) {
      const errMsg = encodeURIComponent(err.message || 'Facebook authorization failed');
      return res.redirect(`${frontendUrl}/accounts?status=error&platform=facebook&message=${errMsg}`);
    }
  }

  @Post('facebook/manual-token')
  @ApiOperation({ summary: 'Connect Facebook Page via direct Page Access Token' })
  async connectFacebookManual(
    @Body('token') token: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.connectFacebookWithToken(userId, token);
  }

  @Get('youtube/connect')
  @ApiOperation({ summary: 'Initiate Google YouTube OAuth flow' })
  async connectYouTube(
    @Query('redirect') redirectOverride?: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.generateYouTubeAuthUrl(userId, redirectOverride);
  }

  @Get('youtube/callback')
  @ApiOperation({ summary: 'Google YouTube & Google Drive OAuth callback handler' })
  async youtubeCallback(
    @Query('code') code: string,
    @Query('state') state: string,
    @Res() res: Response,
  ) {
    const frontendUrl = this.configService.get<string>('FRONTEND_URL', 'http://localhost:5000');
    if (state && state.startsWith('gdrive_') && this.googleDriveService) {
      try {
        await this.googleDriveService.handleOAuthCallback(code, state);
        return res.redirect(`${frontendUrl}/accounts?status=success&platform=google_drive`);
      } catch (err: any) {
        const errMsg = encodeURIComponent(err.message || 'Google Drive authorization failed');
        return res.redirect(`${frontendUrl}/accounts?status=error&platform=google_drive&message=${errMsg}`);
      }
    }
    try {
      await this.socialAccountService.handleYouTubeCallback(code, state);
      return res.redirect(`${frontendUrl}/accounts?status=success&platform=youtube`);
    } catch (err) {
      const errMsg = encodeURIComponent(err.message || 'YouTube authorization failed');
      return res.redirect(`${frontendUrl}/accounts?status=error&platform=youtube&message=${errMsg}`);
    }
  }

  @Get('threads/connect')
  @ApiOperation({ summary: 'Initiate Meta Threads OAuth flow' })
  async connectThreads(
    @Query('redirect') redirectOverride?: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.generateThreadsAuthUrl(userId, redirectOverride);
  }

  @Get('threads/callback')
  @ApiOperation({ summary: 'Meta Threads OAuth callback handler' })
  async threadsCallback(
    @Query('code') code: string,
    @Query('state') state: string,
    @Res() res: Response,
  ) {
    const frontendUrl = this.configService.get<string>('FRONTEND_URL', 'http://localhost:5000');
    try {
      await this.socialAccountService.handleThreadsCallback(code, state);
      return res.redirect(`${frontendUrl}/accounts?status=success&platform=threads`);
    } catch (err) {
      const errMsg = encodeURIComponent(err.message || 'Threads authorization failed');
      return res.redirect(`${frontendUrl}/accounts?status=error&platform=threads&message=${errMsg}`);
    }
  }

  @Post('threads/manual-token')
  @ApiOperation({ summary: 'Connect Threads via direct Token from Meta User Token Generator' })
  async connectThreadsManual(
    @Body('token') token: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.connectThreadsWithToken(userId, token);
  }

  @Get('tiktok/connect')
  @ApiOperation({ summary: 'Initiate TikTok OAuth flow' })
  async connectTikTok(
    @Query('redirect') redirectOverride?: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.generateTikTokAuthUrl(userId, redirectOverride);
  }

  @Get('tiktok/callback')
  @ApiOperation({ summary: 'TikTok OAuth callback handler' })
  async tiktokCallback(
    @Query('code') code: string,
    @Query('state') state: string,
    @Res() res: Response,
  ) {
    const frontendUrl = this.configService.get<string>('FRONTEND_URL', 'http://localhost:5000');
    try {
      await this.socialAccountService.handleTikTokCallback(code, state);
      return res.redirect(`${frontendUrl}/accounts?status=success&platform=tiktok`);
    } catch (err: any) {
      const errMsg = encodeURIComponent(err.message || 'TikTok authorization failed');
      return res.redirect(`${frontendUrl}/accounts?status=error&platform=tiktok&message=${errMsg}`);
    }
  }

  @Post('tiktok/manual-token')
  @ApiOperation({ summary: 'Connect TikTok via direct Access Token' })
  async connectTikTokManual(
    @Body('token') token: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.connectTikTokWithToken(userId, token);
  }

  @Patch(':id/proxy')
  @ApiOperation({ summary: 'Assign or unassign a proxy profile to a social account (enforces per-platform cap)' })
  async assignProxy(
    @Param('id') id: string,
    @Body()
    body: {
      proxyId?: string | null;
      proxyMode?: string;
      forceOverride?: boolean;
    },
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.updateAccountProxy(userId, id, body);
  }

  @Post(':id/refresh')
  @ApiOperation({ summary: 'Force refresh account OAuth access token' })
  async refreshToken(@Param('id') id: string) {
    await this.socialAccountService.refreshAccountToken(id);
    return { success: true, message: 'OAuth token refreshed successfully.' };
  }

  @Delete(':id')
  @ApiOperation({ summary: 'Disconnect a social account' })
  async disconnect(
    @Param('id') id: string,
    @Headers('x-user-id') userIdHeader?: string,
  ) {
    const userId = userIdHeader || DEFAULT_USER_ID;
    return this.socialAccountService.disconnectAccount(userId, id);
  }
}
