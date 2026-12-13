import { Injectable, Logger, Optional } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { SocialAccount } from '@prisma/client';
import axios, { AxiosRequestConfig } from 'axios';
import { AccountStatus, Platform, TaskStatus, parseJson, stringifyJson } from '../common/enums';
import { EncryptionService } from '../common/services/encryption.service';
import { ProxyAgentService } from '../common/services/proxy-agent.service';
import { PrismaService } from '../prisma/prisma.service';

export interface SyncAccountResult {
  accountId: string;
  accountName: string;
  platform: string;
  ok: boolean;
  postsSynced: number;
  hasDeepInsights: boolean;
  scopeWarning?: string | null;
  error?: string;
}

export interface SyncInsightsOptions {
  accountId?: string;
  platform?: string;
  days?: number;
  skipOverview?: boolean;
}

export interface OverviewQueryOptions {
  days?: number;
  platform?: string;
  accountId?: string;
  postSort?: string;
  search?: string;
}

const UTC7_OFFSET_MS = 7 * 60 * 60 * 1000;

function toUtc7DateKey(input: Date | string): string {
  const d = input instanceof Date ? input : new Date(input);
  const shifted = new Date(d.getTime() + UTC7_OFFSET_MS);
  const y = shifted.getUTCFullYear();
  const m = String(shifted.getUTCMonth() + 1).padStart(2, '0');
  const day = String(shifted.getUTCDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function getRecentUtc7DateKeys(days: number): string[] {
  const now = new Date();
  const keys: string[] = [];
  for (let i = days - 1; i >= 0; i--) {
    const dt = new Date(now.getTime() - i * 86400 * 1000);
    keys.push(toUtc7DateKey(dt));
  }
  return keys;
}

function normalizeExternalPostUrl(
  rawUrl?: string | null,
  platform?: string | null,
  externalPostId?: string | null,
): string | null {
  const u = String(rawUrl || '').trim();
  const plat = String(platform || '').toUpperCase();
  const baseByPlatform =
    plat === 'THREADS'
      ? 'https://www.threads.com'
      : plat === 'YOUTUBE'
        ? 'https://www.youtube.com'
        : 'https://www.facebook.com';
  if (u) {
    if (/^https?:\/\//i.test(u)) return u;
    if (u.startsWith('//')) return `https:${u}`;
    if (u.startsWith('/')) return `${baseByPlatform}${u}`;
    if (/^[a-z0-9.-]+\.[a-z]{2,}\//i.test(u)) return `https://${u}`;
  }
  const pid = String(externalPostId || '').trim();
  if (plat === 'FACEBOOK' && pid) return `https://www.facebook.com/${pid}`;
  if (plat === 'YOUTUBE' && pid) return `https://www.youtube.com/watch?v=${pid}`;
  return u || null;
}

function toInt(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, Math.round(n)) : 0;
}

function computeEngagementRate(views: number, reach: number, likes: number, comments: number, shares: number): number {
  const denom = views > 0 ? views : reach;
  if (denom <= 0) return 0;
  return Number((((likes + comments + shares) / denom) * 100).toFixed(2));
}

function isPermissionError(err: any): boolean {
  const status = err?.response?.status;
  const code = err?.response?.data?.error?.code;
  const msg = String(err?.response?.data?.error?.message || err?.message || '').toLowerCase();
  return (
    status === 403 ||
    code === 10 ||
    code === 190 ||
    code === 200 ||
    msg.includes('permission') ||
    msg.includes('read_insights') ||
    msg.includes('threads_manage_insights') ||
    msg.includes('authorized')
  );
}

@Injectable()
export class InsightsService {
  private readonly logger = new Logger(InsightsService.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly configService: ConfigService,
    private readonly encryptionService: EncryptionService,
    @Optional() private readonly proxyAgentService?: ProxyAgentService,
  ) {}

  private isMissingTableError(err: any): boolean {
    const code = String(err?.code || '');
    const msg = String(err?.message || '').toLowerCase();
    return (
      code === 'P2021' ||
      code === 'P2022' ||
      msg.includes('does not exist') ||
      msg.includes('account_insight_snapshots') ||
      msg.includes('post_insight_snapshots')
    );
  }

  private createEmptyOverview(days: number, dbNotMigrated = false) {
    return {
      dbNotMigrated,
      days,
      summary: {
        totalViews: 0,
        totalReach: 0,
        totalEngagement: 0,
        totalFollowers: 0,
        avgEngagementRate: 0,
        publishedPostsTracked: 0,
        viewsDeltaPct: 0,
        reachDeltaPct: 0,
        followersDelta: 0,
        lastSyncedAt: null as string | null,
      },
      trend: getRecentUtc7DateKeys(days).map((date) => ({
        date,
        views: 0,
        reach: 0,
        engagement: 0,
        followers: 0,
      })),
      accounts: [] as any[],
      topPosts: [] as any[],
      bestHours: Array.from({ length: 24 }, (_, hour) => ({
        hour,
        label: `${String(hour).padStart(2, '0')}:00`,
        postsCount: 0,
        totalViews: 0,
        avgViews: 0,
        avgEngagementRate: 0,
      })),
      recommendedSlots: [] as any[],
      scopeWarnings: [] as any[],
    };
  }

  private getAxiosProxyConfig(account: SocialAccount): AxiosRequestConfig {
    try {
      return this.proxyAgentService ? this.proxyAgentService.createAxiosConfigForAccount(account as any) : {};
    } catch {
      return {};
    }
  }

  private async upsertAccountSnapshot(data: {
    socialAccountId: string;
    platform: string;
    snapshotDate: string;
    followersCount?: number;
    fansCount?: number;
    viewsCount?: number;
    reachCount?: number;
    impressionsCount?: number;
    engagementCount?: number;
    postsCount?: number;
    hasDeepInsights?: boolean;
    scopeWarning?: string | null;
    rawMetrics?: unknown;
  }) {
    const syncedAt = new Date();
    const rawMetricsStr = data.rawMetrics !== undefined ? stringifyJson(data.rawMetrics) : undefined;
    await this.prisma.accountInsightSnapshot.upsert({
      where: {
        socialAccountId_snapshotDate: {
          socialAccountId: data.socialAccountId,
          snapshotDate: data.snapshotDate,
        },
      },
      create: {
        socialAccountId: data.socialAccountId,
        platform: data.platform,
        snapshotDate: data.snapshotDate,
        followersCount: toInt(data.followersCount),
        fansCount: toInt(data.fansCount),
        viewsCount: toInt(data.viewsCount),
        reachCount: toInt(data.reachCount),
        impressionsCount: toInt(data.impressionsCount),
        engagementCount: toInt(data.engagementCount),
        postsCount: toInt(data.postsCount),
        hasDeepInsights: Boolean(data.hasDeepInsights),
        scopeWarning: data.scopeWarning ?? null,
        rawMetrics: rawMetricsStr ?? null,
        syncedAt,
      },
      update: {
        ...(data.followersCount !== undefined ? { followersCount: toInt(data.followersCount) } : {}),
        ...(data.fansCount !== undefined ? { fansCount: toInt(data.fansCount) } : {}),
        ...(data.viewsCount !== undefined ? { viewsCount: toInt(data.viewsCount) } : {}),
        ...(data.reachCount !== undefined ? { reachCount: toInt(data.reachCount) } : {}),
        ...(data.impressionsCount !== undefined ? { impressionsCount: toInt(data.impressionsCount) } : {}),
        ...(data.engagementCount !== undefined ? { engagementCount: toInt(data.engagementCount) } : {}),
        ...(data.postsCount !== undefined ? { postsCount: toInt(data.postsCount) } : {}),
        ...(data.hasDeepInsights !== undefined ? { hasDeepInsights: Boolean(data.hasDeepInsights) } : {}),
        ...(data.scopeWarning !== undefined ? { scopeWarning: data.scopeWarning } : {}),
        ...(rawMetricsStr !== undefined ? { rawMetrics: rawMetricsStr } : {}),
        syncedAt,
      },
    });
  }

  private async upsertPostSnapshot(data: {
    socialAccountId: string;
    publishingTaskId?: string | null;
    platform: string;
    externalPostId: string;
    externalPostUrl?: string | null;
    mediaType?: string | null;
    title?: string | null;
    publishedAt?: Date | null;
    viewsCount?: number;
    reachCount?: number;
    likesCount?: number;
    commentsCount?: number;
    sharesCount?: number;
    repostsCount?: number;
    quotesCount?: number;
    avgWatchTimeMs?: number;
    totalWatchTimeMs?: number;
    engagementRate?: number;
    rawMetrics?: unknown;
  }) {
    const syncedAt = new Date();
    const viewsCount = toInt(data.viewsCount);
    const reachCount = toInt(data.reachCount);
    const likesCount = toInt(data.likesCount);
    const commentsCount = toInt(data.commentsCount);
    const sharesCount = toInt(data.sharesCount);
    const repostsCount = toInt(data.repostsCount);
    const quotesCount = toInt(data.quotesCount);
    const er =
      data.engagementRate !== undefined
        ? Number(data.engagementRate)
        : computeEngagementRate(viewsCount, reachCount, likesCount, commentsCount, sharesCount);
    const normalizedUrl = normalizeExternalPostUrl(
      data.externalPostUrl,
      data.platform,
      data.externalPostId,
    );

    await this.prisma.postInsightSnapshot.upsert({
      where: {
        socialAccountId_externalPostId: {
          socialAccountId: data.socialAccountId,
          externalPostId: data.externalPostId,
        },
      },
      create: {
        socialAccountId: data.socialAccountId,
        publishingTaskId: data.publishingTaskId ?? null,
        platform: data.platform,
        externalPostId: data.externalPostId,
        externalPostUrl: normalizedUrl,
        mediaType: data.mediaType ?? null,
        title: data.title ?? null,
        publishedAt: data.publishedAt ?? null,
        viewsCount,
        reachCount,
        likesCount,
        commentsCount,
        sharesCount,
        repostsCount,
        quotesCount,
        avgWatchTimeMs: toInt(data.avgWatchTimeMs),
        totalWatchTimeMs: toInt(data.totalWatchTimeMs),
        engagementRate: Number.isFinite(er) ? er : 0,
        rawMetrics: data.rawMetrics !== undefined ? stringifyJson(data.rawMetrics) : null,
        syncedAt,
      },
      update: {
        ...(data.publishingTaskId ? { publishingTaskId: data.publishingTaskId } : {}),
        ...(normalizedUrl ? { externalPostUrl: normalizedUrl } : {}),
        ...(data.mediaType ? { mediaType: data.mediaType } : {}),
        ...(data.title ? { title: data.title } : {}),
        ...(data.publishedAt ? { publishedAt: data.publishedAt } : {}),
        viewsCount,
        reachCount,
        likesCount,
        commentsCount,
        sharesCount,
        repostsCount,
        quotesCount,
        avgWatchTimeMs: toInt(data.avgWatchTimeMs),
        totalWatchTimeMs: toInt(data.totalWatchTimeMs),
        engagementRate: Number.isFinite(er) ? er : 0,
        ...(data.rawMetrics !== undefined ? { rawMetrics: stringifyJson(data.rawMetrics) } : {}),
        syncedAt,
      },
    });
  }

  async syncFacebookAccount(account: SocialAccount, days = 28): Promise<SyncAccountResult> {
    const apiVersion = this.configService.get<string>('META_API_VERSION', 'v21.0');
    const pageId = account.platformAccountId;
    const token = this.encryptionService.decrypt(account.accessTokenEncrypted);
    const proxyCfg = this.getAxiosProxyConfig(account);
    const todayKey = toUtc7DateKey(new Date());

    let followersCount = 0;
    let fansCount = 0;
    let hasDeepInsights = false;
    let missingReadInsights = false;
    let scopeWarning: string | null = null;

    // 1. Basic Page fields (works with pages_read_engagement even without read_insights)
    try {
      const pageRes = await axios.get(`https://graph.facebook.com/${apiVersion}/${pageId}`, {
        ...proxyCfg,
        params: {
          fields: 'id,name,followers_count,fan_count,picture.type(large)',
          access_token: token,
        },
        timeout: 15000,
      });
      followersCount = toInt(pageRes.data?.followers_count ?? pageRes.data?.fan_count);
      fansCount = toInt(pageRes.data?.fan_count ?? pageRes.data?.followers_count);
    } catch (err: any) {
      if (isPermissionError(err)) {
        scopeWarning = 'Thiếu quyền pages_read_engagement hoặc token Facebook đã hết hạn.';
      }
      this.logger.warn(`FB basic page fetch failed for ${account.accountName}: ${err?.message}`);
    }

    // 2. Deep Page insights (read_insights) with metric fallback
    const untilSec = Math.floor(Date.now() / 1000);
    const sinceSec = untilSec - days * 86400;
    const dailyMap: Record<string, { views: number; reach: number; engagement: number; impressions: number; followersDelta: number }> = {};

    const parseFbInsightsSeries = (seriesList: any[]) => {
      for (const metricObj of seriesList || []) {
        const name = String(metricObj?.name || '');
        for (const pt of metricObj?.values || []) {
          const endTime = pt?.end_time ? toUtc7DateKey(new Date(pt.end_time)) : todayKey;
          if (!dailyMap[endTime]) {
            dailyMap[endTime] = { views: 0, reach: 0, engagement: 0, impressions: 0, followersDelta: 0 };
          }
          const val = typeof pt?.value === 'number' ? pt.value : 0;
          if (name === 'page_impressions_unique') {
            dailyMap[endTime].reach = Math.max(dailyMap[endTime].reach, toInt(val));
          } else if (name === 'page_views_total' || name === 'page_media_view') {
            dailyMap[endTime].views = Math.max(dailyMap[endTime].views, toInt(val));
          } else if (name === 'page_post_engagements') {
            dailyMap[endTime].engagement = Math.max(dailyMap[endTime].engagement, toInt(val));
          } else if (name === 'page_daily_follows_unique') {
            dailyMap[endTime].followersDelta = toInt(val);
          }
        }
      }
    };

    try {
      const insRes = await axios.get(`https://graph.facebook.com/${apiVersion}/${pageId}/insights`, {
        ...proxyCfg,
        params: {
          metric: 'page_impressions_unique,page_post_engagements,page_views_total,page_daily_follows_unique',
          period: 'day',
          since: sinceSec,
          until: untilSec,
          access_token: token,
        },
        timeout: 15000,
      });
      parseFbInsightsSeries(insRes.data?.data || []);
      hasDeepInsights = true;
    } catch (err: any) {
      if (isPermissionError(err)) {
        missingReadInsights = true;
        scopeWarning = 'Thiếu quyền read_insights — kết nối lại Facebook để lấy Reach & Watch Time.';
      } else {
        // Fallback metric set for newer Graph versions where legacy metrics return #100
        try {
          const fallbackRes = await axios.get(`https://graph.facebook.com/${apiVersion}/${pageId}/insights`, {
            ...proxyCfg,
            params: {
              metric: 'page_media_view,page_post_engagements,page_views_total',
              period: 'day',
              since: sinceSec,
              until: untilSec,
              access_token: token,
            },
            timeout: 15000,
          });
          parseFbInsightsSeries(fallbackRes.data?.data || []);
          hasDeepInsights = true;
        } catch (fallbackErr: any) {
          if (isPermissionError(fallbackErr)) {
            missingReadInsights = true;
            scopeWarning = 'Thiếu quyền read_insights — kết nối lại Facebook để lấy Reach & Watch Time.';
          } else {
            this.logger.warn(`FB deep insights fallback failed for ${account.accountName}: ${fallbackErr?.message}`);
          }
        }
      }
    }

    // 3. Collect posts/reels from PublishingTask + Graph endpoints
    const postMap = new Map<
      string,
      {
        externalPostId: string;
        publishingTaskId?: string | null;
        externalPostUrl?: string | null;
        mediaType?: string | null;
        title?: string | null;
        publishedAt?: Date | null;
        viewsCount: number;
        reachCount: number;
        likesCount: number;
        commentsCount: number;
        sharesCount: number;
        avgWatchTimeMs: number;
        totalWatchTimeMs: number;
      }
    >();

    const tasks = await this.prisma.publishingTask.findMany({
      where: {
        socialAccountId: account.id,
        status: TaskStatus.PUBLISHED,
        externalPostId: { not: null },
      },
      include: { content: { select: { title: true, caption: true } } },
      orderBy: { publishedAt: 'desc' },
      take: 40,
    });
    for (const t of tasks) {
      if (!t.externalPostId) continue;
      postMap.set(t.externalPostId, {
        externalPostId: t.externalPostId,
        publishingTaskId: t.id,
        externalPostUrl: t.externalPostUrl,
        mediaType: 'REEL',
        title: t.content?.title || t.content?.caption?.slice(0, 120) || null,
        publishedAt: t.publishedAt || t.createdAt,
        viewsCount: 0,
        reachCount: 0,
        likesCount: 0,
        commentsCount: 0,
        sharesCount: 0,
        avgWatchTimeMs: 0,
        totalWatchTimeMs: 0,
      });
    }

    const fetchFeedList = async (edge: string, mediaType: string) => {
      try {
        const res = await axios.get(`https://graph.facebook.com/${apiVersion}/${pageId}/${edge}`, {
          ...proxyCfg,
          params: {
            fields: 'id,title,description,created_time,permalink_url,views,likes.summary(true),comments.summary(true)',
            limit: 20,
            access_token: token,
          },
          timeout: 15000,
        });
        for (const item of res.data?.data || []) {
          const pid = String(item?.id || '').trim();
          if (!pid) continue;
          const prev = postMap.get(pid);
          postMap.set(pid, {
            externalPostId: pid,
            publishingTaskId: prev?.publishingTaskId ?? null,
            externalPostUrl: item?.permalink_url || prev?.externalPostUrl || `https://www.facebook.com/${pid}`,
            mediaType: prev?.mediaType || mediaType,
            title: item?.title || item?.description?.slice(0, 140) || prev?.title || null,
            publishedAt: item?.created_time ? new Date(item.created_time) : prev?.publishedAt || null,
            viewsCount: Math.max(toInt(item?.views), prev?.viewsCount || 0),
            reachCount: prev?.reachCount || 0,
            likesCount: Math.max(toInt(item?.likes?.summary?.total_count), prev?.likesCount || 0),
            commentsCount: Math.max(toInt(item?.comments?.summary?.total_count), prev?.commentsCount || 0),
            sharesCount: prev?.sharesCount || 0,
            avgWatchTimeMs: prev?.avgWatchTimeMs || 0,
            totalWatchTimeMs: prev?.totalWatchTimeMs || 0,
          });
        }
      } catch (err: any) {
        this.logger.debug(`FB ${edge} fetch skipped for ${account.accountName}: ${err?.message}`);
      }
    };

    await Promise.all([
      fetchFeedList('video_reels', 'REEL'),
      fetchFeedList('videos', 'VIDEO'),
    ]);

    // 4. Per-video deep insights in parallel batches of 5 (skip immediately if read_insights missing)
    const entries = Array.from(postMap.values()).slice(0, 25);
    let postsSynced = 0;
    let totalViewsFromPostsToday = 0;

    const parseVideoMetrics = (p: (typeof entries)[number], rows: any[]) => {
      for (const m of rows || []) {
        const mName = String(m?.name || '');
        const rawVal = m?.values?.[0]?.value;
        const val = typeof rawVal === 'number' ? rawVal : toInt(rawVal);
        if (mName === 'blue_reels_play_count' || mName === 'total_video_views') {
          p.viewsCount = Math.max(p.viewsCount, toInt(val));
        } else if (mName === 'post_impressions_unique' || mName === 'total_video_impressions_unique') {
          p.reachCount = Math.max(p.reachCount, toInt(val));
        } else if (mName === 'post_video_avg_time_watched' || mName === 'total_video_avg_time_watched') {
          p.avgWatchTimeMs = Math.max(p.avgWatchTimeMs, toInt(val));
        } else if (mName === 'post_video_view_time') {
          p.totalWatchTimeMs = Math.max(p.totalWatchTimeMs, toInt(val));
        }
      }
    };

    for (let i = 0; i < entries.length; i += 5) {
      const batch = entries.slice(i, i + 5);
      await Promise.all(
        batch.map(async (p) => {
          if (!missingReadInsights) {
            try {
              const viRes = await axios.get(`https://graph.facebook.com/${apiVersion}/${p.externalPostId}/video_insights`, {
                ...proxyCfg,
                params: {
                  metric: 'blue_reels_play_count,post_impressions_unique,post_video_avg_time_watched,post_video_view_time',
                  access_token: token,
                },
                timeout: 8000,
              });
              parseVideoMetrics(p, viRes.data?.data || []);
              hasDeepInsights = true;
            } catch (err: any) {
              if (isPermissionError(err)) {
                missingReadInsights = true;
                if (!scopeWarning) {
                  scopeWarning = 'Thiếu quyền read_insights — kết nối lại Facebook để lấy Reach & Watch Time.';
                }
              } else {
                try {
                  const viFallback = await axios.get(`https://graph.facebook.com/${apiVersion}/${p.externalPostId}/video_insights`, {
                    ...proxyCfg,
                    params: {
                      metric: 'total_video_views,total_video_impressions_unique,total_video_avg_time_watched',
                      access_token: token,
                    },
                    timeout: 8000,
                  });
                  parseVideoMetrics(p, viFallback.data?.data || []);
                  hasDeepInsights = true;
                } catch (fbErr: any) {
                  if (isPermissionError(fbErr)) {
                    missingReadInsights = true;
                  }
                }
              }
            }
          }

          if (p.viewsCount > 0 || p.likesCount > 0 || p.publishedAt) {
            await this.upsertPostSnapshot({
              socialAccountId: account.id,
              publishingTaskId: p.publishingTaskId,
              platform: Platform.FACEBOOK,
              externalPostId: p.externalPostId,
              externalPostUrl: p.externalPostUrl,
              mediaType: p.mediaType,
              title: p.title,
              publishedAt: p.publishedAt,
              viewsCount: p.viewsCount,
              reachCount: p.reachCount,
              likesCount: p.likesCount,
              commentsCount: p.commentsCount,
              sharesCount: p.sharesCount,
              avgWatchTimeMs: p.avgWatchTimeMs,
              totalWatchTimeMs: p.totalWatchTimeMs,
            });
            postsSynced++;
            totalViewsFromPostsToday += p.viewsCount;
          }
        }),
      );
    }

    const dailyDates = Object.keys(dailyMap).sort();
    for (const dKey of dailyDates) {
      const pt = dailyMap[dKey];
      await this.upsertAccountSnapshot({
        socialAccountId: account.id,
        platform: Platform.FACEBOOK,
        snapshotDate: dKey,
        followersCount,
        fansCount,
        viewsCount: pt.views,
        reachCount: pt.reach,
        impressionsCount: pt.impressions,
        engagementCount: pt.engagement,
        postsCount: postMap.size,
        hasDeepInsights,
        scopeWarning,
        rawMetrics: pt,
      });
    }

    // Ensure today's snapshot always records followers & scopeWarning
    const todayPt = dailyMap[todayKey];
    await this.upsertAccountSnapshot({
      socialAccountId: account.id,
      platform: Platform.FACEBOOK,
      snapshotDate: todayKey,
      followersCount,
      fansCount,
      viewsCount: todayPt ? todayPt.views : totalViewsFromPostsToday,
      reachCount: todayPt ? todayPt.reach : 0,
      engagementCount: todayPt ? todayPt.engagement : 0,
      postsCount: postMap.size,
      hasDeepInsights,
      scopeWarning,
    });

    return {
      accountId: account.id,
      accountName: account.accountName,
      platform: Platform.FACEBOOK,
      ok: true,
      postsSynced,
      hasDeepInsights,
      scopeWarning,
    };
  }

  async syncThreadsAccount(account: SocialAccount, days = 28): Promise<SyncAccountResult> {
    const token = this.encryptionService.decrypt(account.accessTokenEncrypted);
    const proxyCfg = this.getAxiosProxyConfig(account);
    const meta = parseJson<Record<string, any>>(account.metadata, {});
    const threadsUserId = String(meta?.threadsUserId || account.platformAccountId).trim();
    const todayKey = toUtc7DateKey(new Date());

    const untilSec = Math.floor(Date.now() / 1000);
    const sinceSec = untilSec - days * 86400;

    let hasDeepInsights = false;
    let missingThreadsInsights = false;
    let scopeWarning: string | null = null;
    let followersCount = 0;
    let totalViews = 0;
    let totalEngagement = 0;

    try {
      const insRes = await axios.get(`https://graph.threads.net/v1.0/${threadsUserId}/threads_insights`, {
        ...proxyCfg,
        params: {
          metric: 'views,likes,replies,reposts,quotes,followers_count',
          since: sinceSec,
          until: untilSec,
          access_token: token,
        },
        timeout: 10000,
      });
      for (const m of insRes.data?.data || []) {
        const mName = String(m?.name || '');
        const totalVal =
          typeof m?.total_value?.value === 'number'
            ? m.total_value.value
            : (m?.values || []).reduce((acc: number, v: any) => acc + toInt(v?.value), 0);
        if (mName === 'followers_count') followersCount = toInt(totalVal);
        else if (mName === 'views') totalViews = toInt(totalVal);
        else if (['likes', 'replies', 'reposts', 'quotes'].includes(mName)) {
          totalEngagement += toInt(totalVal);
        }
      }
      hasDeepInsights = true;
    } catch (err: any) {
      if (isPermissionError(err) || err?.response?.status === 400 || err?.response?.status === 403) {
        missingThreadsInsights = true;
        scopeWarning = 'Thiếu quyền threads_manage_insights — kết nối lại Threads để xem Insights.';
      } else {
        this.logger.warn(`Threads user insights failed for ${account.accountName}: ${err?.message}`);
      }
    }

    const postMap = new Map<
      string,
      {
        externalPostId: string;
        publishingTaskId?: string | null;
        externalPostUrl?: string | null;
        mediaType?: string | null;
        title?: string | null;
        publishedAt?: Date | null;
      }
    >();

    const tasks = await this.prisma.publishingTask.findMany({
      where: {
        socialAccountId: account.id,
        status: TaskStatus.PUBLISHED,
        externalPostId: { not: null },
      },
      include: { content: { select: { title: true, caption: true } } },
      orderBy: { publishedAt: 'desc' },
      take: 30,
    });
    for (const t of tasks) {
      if (!t.externalPostId) continue;
      postMap.set(t.externalPostId, {
        externalPostId: t.externalPostId,
        publishingTaskId: t.id,
        externalPostUrl: t.externalPostUrl,
        mediaType: 'THREADS',
        title: t.content?.title || t.content?.caption?.slice(0, 120) || null,
        publishedAt: t.publishedAt || t.createdAt,
      });
    }

    try {
      const threadsRes = await axios.get(`https://graph.threads.net/v1.0/${threadsUserId}/threads`, {
        ...proxyCfg,
        params: {
          fields: 'id,text,media_type,permalink,timestamp',
          limit: 20,
          access_token: token,
        },
        timeout: 15000,
      });
      for (const item of threadsRes.data?.data || []) {
        const pid = String(item?.id || '').trim();
        if (!pid) continue;
        const prev = postMap.get(pid);
        postMap.set(pid, {
          externalPostId: pid,
          publishingTaskId: prev?.publishingTaskId ?? null,
          externalPostUrl: item?.permalink || prev?.externalPostUrl || null,
          mediaType: 'THREADS',
          title: item?.text?.slice(0, 140) || prev?.title || null,
          publishedAt: item?.timestamp ? new Date(item.timestamp) : prev?.publishedAt || null,
        });
      }
    } catch (err: any) {
      this.logger.debug(`Threads posts list failed for ${account.accountName}: ${err?.message}`);
    }

    let postsSynced = 0;
    const threadsEntries = Array.from(postMap.values()).slice(0, 25);
    for (let i = 0; i < threadsEntries.length; i += 5) {
      const batch = threadsEntries.slice(i, i + 5);
      await Promise.all(
        batch.map(async (p) => {
          let viewsCount = 0;
          let likesCount = 0;
          let commentsCount = 0;
          let repostsCount = 0;
          let quotesCount = 0;
          if (!missingThreadsInsights) {
            try {
              const piRes = await axios.get(`https://graph.threads.net/v1.0/${p.externalPostId}/insights`, {
                ...proxyCfg,
                params: {
                  metric: 'views,likes,replies,reposts,quotes',
                  access_token: token,
                },
                timeout: 8000,
              });
              for (const m of piRes.data?.data || []) {
                const val = toInt(m?.values?.[0]?.value ?? m?.total_value?.value);
                if (m.name === 'views') viewsCount = val;
                else if (m.name === 'likes') likesCount = val;
                else if (m.name === 'replies') commentsCount = val;
                else if (m.name === 'reposts') repostsCount = val;
                else if (m.name === 'quotes') quotesCount = val;
              }
              hasDeepInsights = true;
            } catch (err: any) {
              if (isPermissionError(err) || err?.response?.status === 403) {
                missingThreadsInsights = true;
                if (!scopeWarning) {
                  scopeWarning = 'Thiếu quyền threads_manage_insights — kết nối lại Threads để xem Insights.';
                }
              }
            }
          }

          const sharesCount = repostsCount + quotesCount;
          await this.upsertPostSnapshot({
            socialAccountId: account.id,
            publishingTaskId: p.publishingTaskId,
            platform: Platform.THREADS,
            externalPostId: p.externalPostId,
            externalPostUrl: p.externalPostUrl,
            mediaType: 'THREADS',
            title: p.title,
            publishedAt: p.publishedAt,
            viewsCount,
            reachCount: viewsCount,
            likesCount,
            commentsCount,
            sharesCount,
            repostsCount,
            quotesCount,
          });
          postsSynced++;
        }),
      );
    }

    await this.upsertAccountSnapshot({
      socialAccountId: account.id,
      platform: Platform.THREADS,
      snapshotDate: todayKey,
      followersCount,
      viewsCount: totalViews,
      reachCount: totalViews,
      engagementCount: totalEngagement,
      postsCount: postMap.size,
      hasDeepInsights,
      scopeWarning,
    });

    return {
      accountId: account.id,
      accountName: account.accountName,
      platform: Platform.THREADS,
      ok: true,
      postsSynced,
      hasDeepInsights,
      scopeWarning,
    };
  }

  async syncYouTubeAccount(account: SocialAccount): Promise<SyncAccountResult> {
    let accessToken = this.encryptionService.decrypt(account.accessTokenEncrypted);
    const proxyCfg = this.getAxiosProxyConfig(account);
    const todayKey = toUtc7DateKey(new Date());

    if (
      account.tokenExpiresAt &&
      account.tokenExpiresAt.getTime() <= Date.now() + 60_000 &&
      account.refreshTokenEncrypted
    ) {
      const clientId = this.configService.get<string>('GOOGLE_CLIENT_ID', '');
      const clientSecret = this.configService.get<string>('GOOGLE_CLIENT_SECRET', '');
      if (clientId && clientSecret) {
        try {
          const refreshToken = this.encryptionService.decrypt(account.refreshTokenEncrypted);
          const tokRes = await axios.post(
            'https://oauth2.googleapis.com/token',
            {
              client_id: clientId,
              client_secret: clientSecret,
              refresh_token: refreshToken,
              grant_type: 'refresh_token',
            },
            { ...proxyCfg, timeout: 15000 },
          );
          if (tokRes.data?.access_token) {
            accessToken = tokRes.data.access_token;
            const expiresIn = toInt(tokRes.data.expires_in) || 3600;
            await this.prisma.socialAccount.update({
              where: { id: account.id },
              data: {
                accessTokenEncrypted: this.encryptionService.encrypt(accessToken),
                tokenExpiresAt: new Date(Date.now() + expiresIn * 1000),
              },
            });
          }
        } catch (err: any) {
          this.logger.warn(`YouTube token refresh failed for ${account.accountName}: ${err?.message}`);
        }
      }
    }

    let followersCount = 0;
    let viewsCount = 0;
    let postsCount = 0;
    let scopeWarning: string | null = null;

    try {
      const chRes = await axios.get('https://www.googleapis.com/youtube/v3/channels', {
        ...proxyCfg,
        params: {
          part: 'statistics,snippet',
          id: account.platformAccountId,
        },
        headers: { Authorization: `Bearer ${accessToken}` },
        timeout: 15000,
      });
      const stats = chRes.data?.items?.[0]?.statistics || {};
      followersCount = toInt(stats.subscriberCount);
      viewsCount = toInt(stats.viewCount);
      postsCount = toInt(stats.videoCount);
    } catch (err: any) {
      if (isPermissionError(err) || err?.response?.status === 401) {
        scopeWarning = 'Token YouTube hết hạn hoặc thiếu quyền youtube.readonly.';
      } else {
        this.logger.warn(`YouTube channel fetch failed for ${account.accountName}: ${err?.message}`);
      }
    }

    const tasks = await this.prisma.publishingTask.findMany({
      where: {
        socialAccountId: account.id,
        status: TaskStatus.PUBLISHED,
        externalPostId: { not: null },
      },
      include: { content: { select: { title: true, caption: true } } },
      orderBy: { publishedAt: 'desc' },
      take: 50,
    });
    const taskByVideoId = new Map<string, (typeof tasks)[number]>();
    for (const t of tasks) {
      if (t.externalPostId) taskByVideoId.set(t.externalPostId, t);
    }

    let postsSynced = 0;
    const videoIds = Array.from(taskByVideoId.keys());
    if (videoIds.length > 0) {
      try {
        const vRes = await axios.get('https://www.googleapis.com/youtube/v3/videos', {
          ...proxyCfg,
          params: {
            part: 'statistics,snippet',
            id: videoIds.slice(0, 50).join(','),
          },
          headers: { Authorization: `Bearer ${accessToken}` },
          timeout: 15000,
        });
        for (const item of vRes.data?.items || []) {
          const vid = String(item?.id || '').trim();
          if (!vid) continue;
          const t = taskByVideoId.get(vid);
          const stats = item?.statistics || {};
          const vViews = toInt(stats.viewCount);
          const vLikes = toInt(stats.likeCount);
          const vComments = toInt(stats.commentCount);
          await this.upsertPostSnapshot({
            socialAccountId: account.id,
            publishingTaskId: t?.id ?? null,
            platform: Platform.YOUTUBE,
            externalPostId: vid,
            externalPostUrl: t?.externalPostUrl || `https://www.youtube.com/watch?v=${vid}`,
            mediaType: 'YOUTUBE',
            title: item?.snippet?.title || t?.content?.title || null,
            publishedAt: item?.snippet?.publishedAt
              ? new Date(item.snippet.publishedAt)
              : t?.publishedAt || null,
            viewsCount: vViews,
            reachCount: vViews,
            likesCount: vLikes,
            commentsCount: vComments,
            sharesCount: 0,
          });
          postsSynced++;
        }
      } catch (err: any) {
        this.logger.warn(`YouTube videos batch fetch failed for ${account.accountName}: ${err?.message}`);
      }
    }

    await this.upsertAccountSnapshot({
      socialAccountId: account.id,
      platform: Platform.YOUTUBE,
      snapshotDate: todayKey,
      followersCount,
      viewsCount,
      postsCount,
      hasDeepInsights: true,
      scopeWarning,
    });

    return {
      accountId: account.id,
      accountName: account.accountName,
      platform: Platform.YOUTUBE,
      ok: true,
      postsSynced,
      hasDeepInsights: true,
      scopeWarning,
    };
  }

  async syncInsights(userId: string, opts: SyncInsightsOptions = {}) {
    const days = Math.min(90, Math.max(1, Number(opts.days) || 28));
    const where: any = {
      userId,
      status: AccountStatus.CONNECTED,
    };
    if (opts.accountId) where.id = String(opts.accountId).trim();
    if (opts.platform && opts.platform.toUpperCase() !== 'ALL') {
      where.platform = opts.platform.toUpperCase();
    }

    const accounts = await this.prisma.socialAccount.findMany({ where });
    const results: SyncAccountResult[] = [];

    // Run in batches of 4 concurrent sync workers
    for (let i = 0; i < accounts.length; i += 4) {
      const batch = accounts.slice(i, i + 4);
      const batchRes = await Promise.all(
        batch.map(async (acc): Promise<SyncAccountResult> => {
          try {
            const p = String(acc.platform || '').toUpperCase();
            if (p === Platform.FACEBOOK) return await this.syncFacebookAccount(acc, days);
            if (p === Platform.THREADS) return await this.syncThreadsAccount(acc, days);
            if (p === Platform.YOUTUBE) return await this.syncYouTubeAccount(acc);
            return {
              accountId: acc.id,
              accountName: acc.accountName,
              platform: p,
              ok: true,
              postsSynced: 0,
              hasDeepInsights: false,
              scopeWarning: `Nền tảng ${p} chưa hỗ trợ Insights tự động.`,
            };
          } catch (err: any) {
            return {
              accountId: acc.id,
              accountName: acc.accountName,
              platform: acc.platform,
              ok: false,
              postsSynced: 0,
              hasDeepInsights: false,
              error: err?.message || 'Sync failed',
            };
          }
        }),
      );
      results.push(...batchRes);
    }

    const syncedAccounts = results.filter((r) => r.ok).length;
    const failedAccounts = results.filter((r) => !r.ok).length;
    const totalPostsSynced = results.reduce((sum, r) => sum + (r.postsSynced || 0), 0);
    const overview = opts.skipOverview
      ? undefined
      : await this.getOverview(userId, {
          days,
          platform: opts.platform,
          accountId: opts.accountId,
        });

    return {
      syncedAccounts,
      failedAccounts,
      totalPostsSynced,
      results,
      ...(overview ? { overview } : {}),
    };
  }

  async getOverview(userId: string, opts: OverviewQueryOptions = {}) {
    const days = Math.min(90, Math.max(1, Number(opts.days) || 28));
    const platformFilter =
      opts.platform && opts.platform.toUpperCase() !== 'ALL' ? opts.platform.toUpperCase() : '';
    const accountIdFilter = String(opts.accountId || '').trim();
    const postSort = String(opts.postSort || 'views').trim();
    const search = String(opts.search || '').trim().toLowerCase();

    try {
      const accountWhere: any = { userId };
      if (platformFilter) accountWhere.platform = platformFilter;
      if (accountIdFilter) accountWhere.id = accountIdFilter;

      const accounts = await this.prisma.socialAccount.findMany({
        where: accountWhere,
        orderBy: [{ platform: 'asc' }, { accountName: 'asc' }],
      });

      const accountIds = accounts.map((a) => a.id);
      const dateKeys = getRecentUtc7DateKeys(days);
      const minDateKey = dateKeys[0];

      const snapshots = accountIds.length
        ? await this.prisma.accountInsightSnapshot.findMany({
            where: {
              socialAccountId: { in: accountIds },
              snapshotDate: { gte: minDateKey },
            },
            orderBy: { snapshotDate: 'asc' },
          })
        : [];

      const postSnapshots = accountIds.length
        ? await this.prisma.postInsightSnapshot.findMany({
            where: { socialAccountId: { in: accountIds } },
            orderBy: { viewsCount: 'desc' },
            take: 250,
          })
        : [];

      // Group snapshots by date and by account
      const trendByDate = new Map<string, { views: number; reach: number; engagement: number; followers: number }>();
      for (const dk of dateKeys) {
        trendByDate.set(dk, { views: 0, reach: 0, engagement: 0, followers: 0 });
      }
      const snapsByAccount = new Map<string, typeof snapshots>();
      for (const s of snapshots) {
        if (!snapsByAccount.has(s.socialAccountId)) snapsByAccount.set(s.socialAccountId, []);
        snapsByAccount.get(s.socialAccountId)!.push(s);

        const bucket = trendByDate.get(s.snapshotDate);
        if (bucket) {
          bucket.views += s.viewsCount;
          bucket.reach += s.reachCount;
          bucket.engagement += s.engagementCount;
          bucket.followers += s.followersCount;
        }
      }

      const postsByAccount = new Map<string, typeof postSnapshots>();
      for (const p of postSnapshots) {
        if (!postsByAccount.has(p.socialAccountId)) postsByAccount.set(p.socialAccountId, []);
        postsByAccount.get(p.socialAccountId)!.push(p);
      }

      const halfIdx = Math.floor(dateKeys.length / 2);
      const prevKeys = new Set(dateKeys.slice(0, halfIdx));
      const currKeys = new Set(dateKeys.slice(halfIdx));

      let prevViewsTotal = 0;
      let currViewsTotal = 0;
      let prevReachTotal = 0;
      let currReachTotal = 0;

      for (const s of snapshots) {
        if (currKeys.has(s.snapshotDate)) {
          currViewsTotal += s.viewsCount;
          currReachTotal += s.reachCount;
        } else if (prevKeys.has(s.snapshotDate)) {
          prevViewsTotal += s.viewsCount;
          prevReachTotal += s.reachCount;
        }
      }

      const calcDeltaPct = (curr: number, prev: number) => {
        if (prev <= 0) return curr > 0 ? 100 : 0;
        return Number((((curr - prev) / prev) * 100).toFixed(1));
      };

      const accountRows: any[] = [];
      const scopeWarnings: any[] = [];
      let lastSyncedAt: Date | null = null;
      let totalFollowers = 0;
      let totalFollowersDelta = 0;

      for (const acc of accounts) {
        const accSnaps = snapsByAccount.get(acc.id) || [];
        const accPosts = postsByAccount.get(acc.id) || [];
        const latestSnap = accSnaps.length ? accSnaps[accSnaps.length - 1] : null;
        const earliestSnap = accSnaps.length ? accSnaps[0] : null;

        if (latestSnap?.syncedAt && (!lastSyncedAt || latestSnap.syncedAt > lastSyncedAt)) {
          lastSyncedAt = latestSnap.syncedAt;
        }

        const followers = latestSnap?.followersCount || 0;
        const followersDelta = latestSnap && earliestSnap ? latestSnap.followersCount - earliestSnap.followersCount : 0;
        totalFollowers += followers;
        totalFollowersDelta += followersDelta;

        const snapViews = accSnaps.reduce((sum, s) => sum + s.viewsCount, 0);
        const snapReach = accSnaps.reduce((sum, s) => sum + s.reachCount, 0);
        const snapEng = accSnaps.reduce((sum, s) => sum + s.engagementCount, 0);

        const postViews = accPosts.reduce((sum, p) => sum + p.viewsCount, 0);
        const postReach = accPosts.reduce((sum, p) => sum + p.reachCount, 0);
        const postEng = accPosts.reduce(
          (sum, p) => sum + p.likesCount + p.commentsCount + p.sharesCount,
          0,
        );

        const views = Math.max(snapViews, postViews);
        const reach = Math.max(snapReach, postReach);
        const engagement = Math.max(snapEng, postEng);
        const denom = views > 0 ? views : reach;
        const engagementRate = denom > 0 ? Number(((engagement / denom) * 100).toFixed(2)) : 0;

        // Health calculation across window halves
        let accPrev = 0;
        let accCurr = 0;
        for (const s of accSnaps) {
          const metricVal = s.reachCount > 0 ? s.reachCount : s.viewsCount;
          if (currKeys.has(s.snapshotDate)) accCurr += metricVal;
          else if (prevKeys.has(s.snapshotDate)) accPrev += metricVal;
        }

        let healthStatus = 'STABLE';
        let healthNote = 'Ổn định';
        if (!latestSnap) {
          healthStatus = 'NEEDS_SYNC';
          healthNote = 'Chưa đồng bộ Insights';
        } else if (accPrev > 0 && accCurr < accPrev * 0.7) {
          healthStatus = 'WARNING_DROP';
          const dropPct = Math.round(((accPrev - accCurr) / accPrev) * 100);
          healthNote = `Tụt reach/views ${dropPct}% so với nửa kỳ trước`;
        } else if (
          followersDelta > 0 &&
          earliestSnap &&
          earliestSnap.followersCount > 0 &&
          followersDelta / earliestSnap.followersCount >= 0.1
        ) {
          healthStatus = 'GROWING';
          healthNote = `Tăng trưởng tốt (+${followersDelta} followers)`;
        } else if (accPrev > 0 && accCurr >= accPrev * 1.1) {
          healthStatus = 'GROWING';
          const upPct = Math.round(((accCurr - accPrev) / accPrev) * 100);
          healthNote = `Tăng +${upPct}% so với nửa kỳ trước`;
        }

        if (latestSnap?.scopeWarning) {
          scopeWarnings.push({
            accountId: acc.id,
            accountName: acc.accountName,
            platform: acc.platform,
            warning: latestSnap.scopeWarning,
          });
        }

        accountRows.push({
          id: acc.id,
          platform: acc.platform,
          platformAccountId: acc.platformAccountId,
          accountName: acc.accountName,
          avatarUrl: acc.avatarUrl,
          status: acc.status,
          followers,
          followersDelta,
          views,
          reach,
          engagement,
          engagementRate,
          postsTracked: accPosts.length,
          hasDeepInsights: Boolean(latestSnap?.hasDeepInsights),
          scopeWarning: latestSnap?.scopeWarning || null,
          healthStatus,
          healthNote,
          syncedAt: latestSnap?.syncedAt?.toISOString() || null,
        });
      }

      const accNameMap = new Map(accounts.map((a) => [a.id, a.accountName]));

      // Best hours (UTC+7)
      const hourBuckets = Array.from({ length: 24 }, (_, hour) => ({
        hour,
        label: `${String(hour).padStart(2, '0')}:00`,
        postsCount: 0,
        totalViews: 0,
        totalEr: 0,
      }));
      for (const p of postSnapshots) {
        if (!p.publishedAt) continue;
        const hUtc7 = (p.publishedAt.getUTCHours() + 7) % 24;
        hourBuckets[hUtc7].postsCount += 1;
        hourBuckets[hUtc7].totalViews += p.viewsCount;
        hourBuckets[hUtc7].totalEr += p.engagementRate;
      }
      const bestHours = hourBuckets.map((b) => ({
        hour: b.hour,
        label: b.label,
        postsCount: b.postsCount,
        totalViews: b.totalViews,
        avgViews: b.postsCount > 0 ? Math.round(b.totalViews / b.postsCount) : 0,
        avgEngagementRate: b.postsCount > 0 ? Number((b.totalEr / b.postsCount).toFixed(2)) : 0,
      }));
      const recommendedSlots = [...bestHours]
        .filter((h) => h.postsCount > 0)
        .sort((a, b) => b.avgViews - a.avgViews || b.postsCount - a.postsCount)
        .slice(0, 3);

      // Filter & sort posts
      let filteredPosts = postSnapshots.map((p) => ({
        id: p.id,
        socialAccountId: p.socialAccountId,
        accountName: accNameMap.get(p.socialAccountId) || '',
        platform: p.platform,
        externalPostId: p.externalPostId,
        externalPostUrl: normalizeExternalPostUrl(p.externalPostUrl, p.platform, p.externalPostId),
        mediaType: p.mediaType || 'VIDEO',
        title: p.title || p.externalPostId,
        publishedAt: p.publishedAt ? p.publishedAt.toISOString() : null,
        viewsCount: p.viewsCount,
        reachCount: p.reachCount,
        likesCount: p.likesCount,
        commentsCount: p.commentsCount,
        sharesCount: p.sharesCount,
        repostsCount: p.repostsCount,
        quotesCount: p.quotesCount,
        avgWatchTimeMs: p.avgWatchTimeMs,
        totalWatchTimeMs: p.totalWatchTimeMs,
        engagementRate: p.engagementRate,
      }));

      if (search) {
        filteredPosts = filteredPosts.filter(
          (p) =>
            p.title.toLowerCase().includes(search) ||
            p.accountName.toLowerCase().includes(search) ||
            p.externalPostId.toLowerCase().includes(search),
        );
      }

      filteredPosts.sort((a, b) => {
        if (postSort === 'engagementRate') return b.engagementRate - a.engagementRate;
        if (postSort === 'likes') return b.likesCount - a.likesCount;
        if (postSort === 'publishedAt') {
          return (b.publishedAt ? Date.parse(b.publishedAt) : 0) - (a.publishedAt ? Date.parse(a.publishedAt) : 0);
        }
        return b.viewsCount - a.viewsCount;
      });

      const totalViews = accountRows.reduce((s, a) => s + a.views, 0);
      const totalReach = accountRows.reduce((s, a) => s + a.reach, 0);
      const totalEngagement = accountRows.reduce((s, a) => s + a.engagement, 0);
      const summaryDenom = totalViews > 0 ? totalViews : totalReach;
      const avgEngagementRate = summaryDenom > 0 ? Number(((totalEngagement / summaryDenom) * 100).toFixed(2)) : 0;

      return {
        dbNotMigrated: false,
        days,
        summary: {
          totalViews,
          totalReach,
          totalEngagement,
          totalFollowers,
          avgEngagementRate,
          publishedPostsTracked: postSnapshots.length,
          viewsDeltaPct: calcDeltaPct(currViewsTotal, prevViewsTotal),
          reachDeltaPct: calcDeltaPct(currReachTotal, prevReachTotal),
          followersDelta: totalFollowersDelta,
          lastSyncedAt: lastSyncedAt ? lastSyncedAt.toISOString() : null,
        },
        trend: dateKeys.map((date) => ({
          date,
          ...(trendByDate.get(date) || { views: 0, reach: 0, engagement: 0, followers: 0 }),
        })),
        accounts: accountRows,
        topPosts: filteredPosts.slice(0, 50),
        bestHours,
        recommendedSlots,
        scopeWarnings,
      };
    } catch (err: any) {
      if (this.isMissingTableError(err)) {
        return this.createEmptyOverview(days, true);
      }
      throw err;
    }
  }

  async exportSnapshot(userId: string, days = 28) {
    const overview = await this.getOverview(userId, { days });
    return {
      schema_version: '1.0',
      generated_at: new Date().toISOString(),
      timeframe_days: overview.days,
      summary: overview.summary,
      accounts: overview.accounts,
      top_posts: overview.topPosts,
      best_hours_utc7: overview.bestHours,
      recommended_drip_hours_utc7: overview.recommendedSlots,
      scope_warnings: overview.scopeWarnings,
    };
  }
}
