import { Injectable, Logger, BadRequestException, Optional, UnauthorizedException } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { SocialAccount, Content, Media } from '@prisma/client';
import { Platform } from '../../common/enums';
import {
  SocialPlatformAdapter,
  PublishResult,
  ValidationResult,
} from './social-platform.adapter.interface';
import { EncryptionService } from '../../common/services/encryption.service';
import { ProxyAgentService } from '../../common/services/proxy-agent.service';
import { StorageService } from '../../storage/storage.service';
import axios from 'axios';

@Injectable()
export class ThreadsAdapter implements SocialPlatformAdapter {
  readonly platform = Platform.THREADS;
  private readonly logger = new Logger(ThreadsAdapter.name);

  constructor(
    private readonly configService: ConfigService,
    private readonly encryptionService: EncryptionService,
    private readonly storageService: StorageService,
    @Optional() private readonly proxyAgentService?: ProxyAgentService,
  ) {}

  async validateContent(content: Content, media?: Media[]): Promise<ValidationResult> {
    const errors: string[] = [];
    const text = [content.caption || content.title || '', content.hashtags || ''].filter(Boolean).join('\n\n');

    if (!text && (!media || media.length === 0)) {
      errors.push('Threads post must contain either text content or at least one media item.');
    }

    if (text.length > 500) {
      errors.push(`Threads text cannot exceed 500 characters. Currently: ${text.length} characters.`);
    }

    if (media && media.length > 0) {
      for (const m of media) {
        if (!m.mimeType.startsWith('image/') && !m.mimeType.startsWith('video/')) {
          errors.push(`Unsupported media MIME type for Threads: ${m.mimeType}`);
        }
        if (m.mimeType.startsWith('video/') && m.fileSize > 500 * 1024 * 1024) {
          errors.push('Video exceeds Threads maximum size limit (500 MB).');
        }
      }
    }

    return { valid: errors.length === 0, errors };
  }

  async publishPost(account: SocialAccount, content: Content, media?: Media[]): Promise<PublishResult> {
    const threadsUserId = account.platformAccountId;
    const userAccessToken = this.encryptionService.decrypt(account.accessTokenEncrypted);

    // Prepare text message (max 500 chars for Threads)
    let messageText = content.caption || content.title || '';
    if (content.hashtags) {
      messageText = messageText ? `${messageText}\n\n${content.hashtags}` : content.hashtags;
    }
    if (messageText.length > 500) {
      messageText = messageText.substring(0, 497) + '...';
    }

    const firstMedia = media && media.length > 0 ? media[0] : null;
    let mediaPublicUrl = '';
    const proxyCfg = this.proxyAgentService ? this.proxyAgentService.createAxiosConfigForAccount(account as any) : {};
    const proxyInfo = (account as any)?.proxy;
    const proxyMeta =
      String((account as any)?.proxyMode || '').toUpperCase() === 'PROXY_ALL' && proxyInfo
        ? { proxyLabel: proxyInfo.label, proxyResolvedIp: proxyInfo.lastResolvedIp || undefined }
        : {};

    try {
      // Step 1: Create Media Container on Threads
      const containerParams: Record<string, any> = {
        access_token: userAccessToken,
      };

      if (messageText) {
        containerParams.text = messageText;
      }

      if (firstMedia) {
        mediaPublicUrl = this.storageService.getPublicUrl(firstMedia.storageKey);
        if (!/^https:\/\//i.test(mediaPublicUrl)) {
          throw new BadRequestException(
            `Threads yêu cầu URL media dạng HTTPS công khai (hiện tại: ${mediaPublicUrl || 'rỗng'}). Hãy kiểm tra cấu hình PUBLIC_API_URL / RAILWAY_PUBLIC_DOMAIN hoặc kết nối Google Drive.`,
          );
        }
        if (firstMedia.mimeType.startsWith('video/')) {
          containerParams.media_type = 'VIDEO';
          containerParams.video_url = mediaPublicUrl;
        } else {
          containerParams.media_type = 'IMAGE';
          containerParams.image_url = mediaPublicUrl;
        }
      } else {
        containerParams.media_type = 'TEXT';
      }

      this.logger.log(
        `Creating Threads container for user ${threadsUserId} (Type: ${containerParams.media_type}, MediaURL: ${mediaPublicUrl || 'none'})...`,
      );

      const containerRes = await axios.post(
        `https://graph.threads.net/v1.0/${threadsUserId}/threads`,
        null,
        { ...proxyCfg, params: containerParams },
      );

      const containerId = containerRes.data?.id;
      if (!containerId) {
        throw new Error(`Failed to create Threads container: ${JSON.stringify(containerRes.data)}`);
      }

      this.logger.log(`Threads container created: ${containerId}. Checking readiness...`);

      // Step 2: If media (image/video), wait until status is FINISHED / PUBLISHED
      let alreadyPublishedFromPoll = false;
      if (firstMedia) {
        let isReady = false;
        let attempts = 0;
        const maxAttempts = 20;
        const pollDelayMs = firstMedia.mimeType.startsWith('video/') ? 3000 : 2000;

        while (!isReady && attempts < maxAttempts) {
          await new Promise((r) => setTimeout(r, pollDelayMs));
          attempts++;

          try {
            const statusRes = await axios.get(`https://graph.threads.net/v1.0/${containerId}`, {
              ...proxyCfg,
              params: {
                fields: 'status,error_message',
                access_token: userAccessToken,
              },
            });

            const status = statusRes.data?.status;
            this.logger.log(`Threads container ${containerId} status: ${status} (attempt ${attempts}/${maxAttempts})`);

            if (status === 'FINISHED' || status === 'PUBLISHED') {
              isReady = true;
              if (status === 'PUBLISHED') {
                alreadyPublishedFromPoll = true;
              }
            } else if (status === 'ERROR' || status === 'EXPIRED') {
              throw new Error(
                `Threads media processing error (${status}): ${statusRes.data?.error_message || 'Unknown processing error'}`,
              );
            }
          } catch (pollErr) {
            if (pollErr?.message?.startsWith('Threads media processing error')) {
              throw pollErr;
            }
            this.logger.warn(`Polling container status warning: ${pollErr.message}`);
          }
        }
      }

      // Step 3: Publish the Container (with 1-shot retry for Meta propagation race)
      let postId = containerId;
      if (!alreadyPublishedFromPoll) {
        this.logger.log(`Publishing Threads container ${containerId}...`);
        let publishRes: any;
        try {
          publishRes = await axios.post(
            `https://graph.threads.net/v1.0/${threadsUserId}/threads_publish`,
            null,
            {
              ...proxyCfg,
              params: {
                creation_id: containerId,
                access_token: userAccessToken,
              },
            },
          );
        } catch (pubErr: any) {
          const errObj = pubErr?.response?.data?.error;
          const httpStatus = pubErr?.response?.status;
          const isTransient = Boolean(
            errObj?.is_transient ||
              (httpStatus && httpStatus >= 500) ||
              errObj?.code === 1 ||
              errObj?.code === 2,
          );
          if (!isTransient) {
            throw pubErr;
          }
          this.logger.warn(
            `Transient threads_publish error (${errObj?.code || httpStatus}), waiting 3000ms before checking/retrying...`,
          );
          await new Promise((r) => setTimeout(r, 3000));
          const recheck = await axios
            .get(`https://graph.threads.net/v1.0/${containerId}`, {
              ...proxyCfg,
              params: { fields: 'status,error_message', access_token: userAccessToken },
            })
            .catch(() => null);
          const recheckStatus = recheck?.data?.status;
          if (recheckStatus === 'PUBLISHED') {
            publishRes = { data: { id: containerId } };
          } else {
            publishRes = await axios.post(
              `https://graph.threads.net/v1.0/${threadsUserId}/threads_publish`,
              null,
              {
                ...proxyCfg,
                params: {
                  creation_id: containerId,
                  access_token: userAccessToken,
                },
              },
            );
          }
        }
        postId = publishRes.data?.id || containerId;
      }

      const cleanUsername = (account.accountName || '').replace(/^@/, '');
      const externalPostUrl = `https://www.threads.net/@${cleanUsername}/post/${postId}`;

      this.logger.log(`Threads post published successfully: ${externalPostUrl}`);

      return {
        success: true,
        externalPostId: postId,
        externalPostUrl,
        metadata: {
          containerId,
          postId,
          mediaPublicUrl: mediaPublicUrl || undefined,
          ...proxyMeta,
          publishedAt: new Date().toISOString(),
        },
      };
    } catch (err) {
      if (err instanceof BadRequestException || err instanceof UnauthorizedException) {
        throw err;
      }
      const errResponse = err.response?.data;
      const errObj = errResponse?.error;
      const baseMsg = errObj?.message || errResponse?.error_message || err.message;
      const userMsg = errObj?.error_user_msg ? ` — ${errObj.error_user_msg}` : '';
      const code = errObj?.code;
      const subcode = errObj?.error_subcode ? ` (subcode ${errObj.error_subcode})` : '';
      const fullMsg = `${baseMsg}${userMsg}${subcode}`;

      this.logger.error(`Threads Publish Error (Code: ${code}${subcode}): ${fullMsg}`);

      if (code === 190) {
        throw new UnauthorizedException(`Threads access token expired or revoked. Re-authentication required.`);
      }

      throw new BadRequestException(`Threads API publishing error: ${fullMsg}`);
    }
  }
}
