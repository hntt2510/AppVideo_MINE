import { Test, TestingModule } from '@nestjs/testing';
import { ConfigService } from '@nestjs/config';
import axios from 'axios';
import { AccountStatus, Platform, TaskStatus } from '../common/enums';
import { EncryptionService } from '../common/services/encryption.service';
import { ProxyAgentService } from '../common/services/proxy-agent.service';
import { PrismaService } from '../prisma/prisma.service';
import { InsightsService } from './insights.service';

jest.mock('axios');
const mockedAxios = axios as jest.Mocked<typeof axios>;

describe('InsightsService', () => {
  let service: InsightsService;
  let prisma: any;

  beforeEach(async () => {
    jest.clearAllMocks();

    prisma = {
      socialAccount: {
        findMany: jest.fn(),
        update: jest.fn(),
      },
      publishingTask: {
        findMany: jest.fn().mockResolvedValue([]),
      },
      accountInsightSnapshot: {
        upsert: jest.fn().mockResolvedValue({}),
        findMany: jest.fn().mockResolvedValue([]),
      },
      postInsightSnapshot: {
        upsert: jest.fn().mockResolvedValue({}),
        findMany: jest.fn().mockResolvedValue([]),
      },
    };

    const module: TestingModule = await Test.createTestingModule({
      providers: [
        InsightsService,
        { provide: PrismaService, useValue: prisma },
        {
          provide: ConfigService,
          useValue: {
            get: jest.fn((key: string, def?: any) => {
              if (key === 'META_API_VERSION') return 'v21.0';
              if (key === 'GOOGLE_CLIENT_ID') return 'yt-client-id';
              if (key === 'GOOGLE_CLIENT_SECRET') return 'yt-client-secret';
              return def;
            }),
          },
        },
        {
          provide: EncryptionService,
          useValue: {
            decrypt: jest.fn((val: string) => val.replace(/^enc:/, '')),
            encrypt: jest.fn((val: string) => `enc:${val}`),
          },
        },
        {
          provide: ProxyAgentService,
          useValue: {
            createAxiosConfigForAccount: jest.fn(() => ({})),
          },
        },
      ],
    }).compile();

    service = module.get<InsightsService>(InsightsService);
  });

  it('falls back gracefully when Facebook page lacks read_insights while keeping basic followers and post stats', async () => {
    const fbAccount = {
      id: 'acc-fb-1',
      userId: 'user-1',
      platform: Platform.FACEBOOK,
      platformAccountId: 'page_123',
      accountName: 'Hay Ho Moi Ngay',
      accessTokenEncrypted: 'enc:fb-page-token',
      metadata: '{}',
    } as any;

    prisma.publishingTask.findMany.mockResolvedValue([
      {
        id: 'task-1',
        socialAccountId: 'acc-fb-1',
        status: TaskStatus.PUBLISHED,
        externalPostId: 'reel_99',
        externalPostUrl: 'https://facebook.com/reel/99',
        publishedAt: new Date('2026-12-10T11:00:00Z'), // 18:00 UTC+7
        createdAt: new Date('2026-12-10T11:00:00Z'),
        content: { title: 'Meo don may giat', caption: 'Cap' },
      },
    ]);

    mockedAxios.get.mockImplementation(async (url: string) => {
      if (url.endsWith('/page_123')) {
        return { data: { id: 'page_123', name: 'Hay Ho Moi Ngay', followers_count: 15200, fan_count: 15000 } };
      }
      if (url.endsWith('/page_123/insights')) {
        const err: any = new Error('Forbidden');
        err.response = { status: 403, data: { error: { code: 200, message: 'Missing read_insights permission' } } };
        throw err;
      }
      if (url.endsWith('/page_123/video_reels')) {
        return {
          data: {
            data: [
              {
                id: 'reel_99',
                description: 'Meo don may giat',
                created_time: '2026-12-10T11:00:00Z',
                views: 4200,
                likes: { summary: { total_count: 210 } },
                comments: { summary: { total_count: 18 } },
              },
            ],
          },
        };
      }
      if (url.endsWith('/page_123/videos')) {
        return { data: { data: [] } };
      }
      if (url.endsWith('/reel_99/video_insights')) {
        const err: any = new Error('Forbidden');
        err.response = { status: 403, data: { error: { code: 200, message: 'read_insights required' } } };
        throw err;
      }
      return { data: {} };
    });

    const res = await service.syncFacebookAccount(fbAccount, 7);

    expect(res.ok).toBe(true);
    expect(res.hasDeepInsights).toBe(false);
    expect(res.scopeWarning).toContain('read_insights');
    expect(res.postsSynced).toBe(1);
    expect(prisma.postInsightSnapshot.upsert).toHaveBeenCalledWith(
      expect.objectContaining({
        create: expect.objectContaining({
          externalPostId: 'reel_99',
          viewsCount: 4200,
          likesCount: 210,
          commentsCount: 18,
        }),
      }),
    );
    expect(prisma.accountInsightSnapshot.upsert).toHaveBeenCalledWith(
      expect.objectContaining({
        create: expect.objectContaining({
          followersCount: 15200,
          hasDeepInsights: false,
        }),
      }),
    );
  });

  it('syncs Facebook deep insights and Reels/Video insights accurately', async () => {
    const fbAccount = {
      id: 'acc-fb-2',
      userId: 'user-1',
      platform: Platform.FACEBOOK,
      platformAccountId: 'page_456',
      accountName: 'Sam Do Moi',
      accessTokenEncrypted: 'enc:fb-deep-token',
      metadata: '{}',
    } as any;

    mockedAxios.get.mockImplementation(async (url: string) => {
      if (url.endsWith('/page_456')) {
        return { data: { followers_count: 50000, fan_count: 48000 } };
      }
      if (url.endsWith('/page_456/insights')) {
        return {
          data: {
            data: [
              {
                name: 'page_impressions_unique',
                values: [{ value: 12000, end_time: '2026-12-10T23:59:59+0000' }],
              },
              {
                name: 'page_views_total',
                values: [{ value: 15500, end_time: '2026-12-10T23:59:59+0000' }],
              },
              {
                name: 'page_post_engagements',
                values: [{ value: 930, end_time: '2026-12-10T23:59:59+0000' }],
              },
            ],
          },
        };
      }
      if (url.endsWith('/page_456/video_reels')) {
        return {
          data: {
            data: [{ id: 'vid_77', description: 'Review do gia dung', created_time: '2026-12-10T05:00:00Z' }],
          },
        };
      }
      if (url.endsWith('/page_456/videos')) {
        return { data: { data: [] } };
      }
      if (url.endsWith('/vid_77/video_insights')) {
        return {
          data: {
            data: [
              { name: 'blue_reels_play_count', values: [{ value: 25000 }] },
              { name: 'post_impressions_unique', values: [{ value: 19000 }] },
              { name: 'post_video_avg_time_watched', values: [{ value: 14500 }] },
            ],
          },
        };
      }
      return { data: {} };
    });

    const res = await service.syncFacebookAccount(fbAccount, 7);

    expect(res.hasDeepInsights).toBe(true);
    expect(res.scopeWarning).toBeNull();
    expect(res.postsSynced).toBe(1);
    expect(prisma.postInsightSnapshot.upsert).toHaveBeenCalledWith(
      expect.objectContaining({
        create: expect.objectContaining({
          externalPostId: 'vid_77',
          viewsCount: 25000,
          reachCount: 19000,
          avgWatchTimeMs: 14500,
        }),
      }),
    );
  });

  it('syncs Threads insights and gracefully flags missing threads_manage_insights', async () => {
    const thAccount = {
      id: 'acc-th-1',
      userId: 'user-1',
      platform: Platform.THREADS,
      platformAccountId: 'th_111',
      accountName: '@tyty_bando.1',
      accessTokenEncrypted: 'enc:th-token',
      metadata: JSON.stringify({ threadsUserId: 'th_111' }),
    } as any;

    mockedAxios.get.mockImplementation(async (url: string) => {
      if (url.includes('/threads_insights')) {
        const err: any = new Error('Forbidden');
        err.response = { status: 403, data: { error: { code: 10, message: 'threads_manage_insights missing' } } };
        throw err;
      }
      if (url.endsWith('/th_111/threads')) {
        return { data: { data: [{ id: 'th_post_1', text: 'Test post', timestamp: '2026-12-10T11:00:00Z' }] } };
      }
      if (url.endsWith('/th_post_1/insights')) {
        const err: any = new Error('Forbidden');
        err.response = { status: 403, data: { error: { message: 'threads_manage_insights missing' } } };
        throw err;
      }
      return { data: {} };
    });

    const res = await service.syncThreadsAccount(thAccount, 7);
    expect(res.ok).toBe(true);
    expect(res.hasDeepInsights).toBe(false);
    expect(res.scopeWarning).toContain('threads_manage_insights');
    expect(res.postsSynced).toBe(1);
  });

  it('syncs YouTube channel stats and batched video statistics', async () => {
    const ytAccount = {
      id: 'acc-yt-1',
      userId: 'user-1',
      platform: Platform.YOUTUBE,
      platformAccountId: 'UC_CHANNEL_1',
      accountName: 'Lua Do Ngon',
      accessTokenEncrypted: 'enc:yt-access',
      refreshTokenEncrypted: null,
      tokenExpiresAt: new Date(Date.now() + 3600_000),
      metadata: '{}',
    } as any;

    prisma.publishingTask.findMany.mockResolvedValue([
      {
        id: 'yt-task-1',
        socialAccountId: 'acc-yt-1',
        status: TaskStatus.PUBLISHED,
        externalPostId: 'yt_vid_abc',
        publishedAt: new Date('2026-12-10T02:00:00Z'), // 09:00 UTC+7
        content: { title: 'Short hay' },
      },
    ]);

    mockedAxios.get.mockImplementation(async (url: string) => {
      if (url.includes('/youtube/v3/channels')) {
        return {
          data: {
            items: [{ statistics: { subscriberCount: '8900', viewCount: '450000', videoCount: '42' } }],
          },
        };
      }
      if (url.includes('/youtube/v3/videos')) {
        return {
          data: {
            items: [
              {
                id: 'yt_vid_abc',
                snippet: { title: 'Short hay', publishedAt: '2026-12-10T02:00:00Z' },
                statistics: { viewCount: '12345', likeCount: '600', commentCount: '25' },
              },
            ],
          },
        };
      }
      return { data: {} };
    });

    const res = await service.syncYouTubeAccount(ytAccount);
    expect(res.ok).toBe(true);
    expect(res.postsSynced).toBe(1);
    expect(prisma.postInsightSnapshot.upsert).toHaveBeenCalledWith(
      expect.objectContaining({
        create: expect.objectContaining({
          externalPostId: 'yt_vid_abc',
          viewsCount: 12345,
          likesCount: 600,
          commentsCount: 25,
        }),
      }),
    );
  });

  it('computes WARNING_DROP health and UTC+7 recommended golden hours in getOverview', async () => {
    const today = new Date();
    const shiftKey = (daysAgo: number) => {
      const d = new Date(today.getTime() - daysAgo * 86400 * 1000 + 7 * 3600 * 1000);
      return d.toISOString().slice(0, 10);
    };

    prisma.socialAccount.findMany.mockResolvedValue([
      {
        id: 'acc-drop',
        platform: Platform.FACEBOOK,
        platformAccountId: 'pg1',
        accountName: 'Page Tut Reach',
        avatarUrl: null,
        status: 'CONNECTED',
      },
    ]);

    prisma.accountInsightSnapshot.findMany.mockResolvedValue([
      {
        socialAccountId: 'acc-drop',
        snapshotDate: shiftKey(6), // first half
        followersCount: 10000,
        viewsCount: 5000,
        reachCount: 4000,
        engagementCount: 200,
        hasDeepInsights: true,
        scopeWarning: null,
        syncedAt: today,
      },
      {
        socialAccountId: 'acc-drop',
        snapshotDate: shiftKey(1), // second half
        followersCount: 10050,
        viewsCount: 1000,
        reachCount: 800,
        engagementCount: 40,
        hasDeepInsights: true,
        scopeWarning: null,
        syncedAt: today,
      },
    ]);

    prisma.postInsightSnapshot.findMany.mockResolvedValue([
      {
        id: 'p1',
        socialAccountId: 'acc-drop',
        platform: Platform.FACEBOOK,
        externalPostId: 'v1',
        externalPostUrl: 'https://fb.com/v1',
        mediaType: 'REEL',
        title: 'Best Slot 18h',
        publishedAt: new Date('2026-12-10T11:15:00Z'), // 18:15 UTC+7
        viewsCount: 9500,
        reachCount: 8000,
        likesCount: 300,
        commentsCount: 20,
        sharesCount: 10,
        repostsCount: 0,
        quotesCount: 0,
        avgWatchTimeMs: 12000,
        totalWatchTimeMs: 900000,
        engagementRate: 3.47,
      },
      {
        id: 'p2',
        socialAccountId: 'acc-drop',
        platform: Platform.FACEBOOK,
        externalPostId: 'v2',
        externalPostUrl: 'https://fb.com/v2',
        mediaType: 'REEL',
        title: 'Morning 09h',
        publishedAt: new Date('2026-12-10T02:00:00Z'), // 09:00 UTC+7
        viewsCount: 2200,
        reachCount: 1800,
        likesCount: 60,
        commentsCount: 4,
        sharesCount: 2,
        repostsCount: 0,
        quotesCount: 0,
        avgWatchTimeMs: 8000,
        totalWatchTimeMs: 100000,
        engagementRate: 3.0,
      },
    ]);

    const overview = await service.getOverview('user-1', { days: 8 });
    expect(overview.accounts[0].healthStatus).toBe('WARNING_DROP');
    expect(overview.recommendedSlots[0].hour).toBe(18);
    expect(overview.recommendedSlots[0].avgViews).toBe(9500);
    expect(overview.recommendedSlots[1].hour).toBe(9);
  });

  it('normalizes relative Meta reel/watch permalinks into full facebook.com URLs in getOverview', async () => {
    const today = new Date();
    prisma.socialAccount.findMany.mockResolvedValue([
      {
        id: 'acc-fb-rel',
        platform: Platform.FACEBOOK,
        platformAccountId: 'page_rel',
        accountName: 'Hay Ho Moi Ngay',
        status: AccountStatus.CONNECTED,
        metadata: '{}',
        updatedAt: today,
      },
    ]);
    prisma.accountInsightSnapshot.findMany.mockResolvedValue([]);
    prisma.postInsightSnapshot.findMany.mockResolvedValue([
      {
        id: 'p-rel',
        socialAccountId: 'acc-fb-rel',
        platform: Platform.FACEBOOK,
        externalPostId: '1625912439576963',
        externalPostUrl: '/reel/1625912439576963/',
        mediaType: 'REEL',
        title: 'Meo phoi do',
        publishedAt: today,
        viewsCount: 256,
        reachCount: 0,
        likesCount: 1,
        commentsCount: 0,
        sharesCount: 0,
        repostsCount: 0,
        quotesCount: 0,
        avgWatchTimeMs: 0,
        totalWatchTimeMs: 0,
        engagementRate: 0.39,
      },
    ]);

    const overview = await service.getOverview('user-1', { days: 28 });
    expect(overview.topPosts[0].externalPostUrl).toBe('https://www.facebook.com/reel/1625912439576963/');
  });
});
