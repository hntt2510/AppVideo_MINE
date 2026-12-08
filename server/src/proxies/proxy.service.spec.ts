import { Test, TestingModule } from '@nestjs/testing';
import { ConfigService } from '@nestjs/config';
import { BadRequestException } from '@nestjs/common';
import { PrismaService } from '../prisma/prisma.service';
import { EncryptionService } from '../common/services/encryption.service';
import { ProxyAgentService } from '../common/services/proxy-agent.service';
import { ProxyService } from './proxy.service';

describe('ProxyService', () => {
  let service: ProxyService;
  let prismaMock: any;

  beforeEach(async () => {
    prismaMock = {
      ensureUserExists: jest.fn().mockResolvedValue(undefined),
      proxyProfile: {
        findMany: jest.fn(),
        findFirst: jest.fn(),
        create: jest.fn(),
        update: jest.fn(),
        delete: jest.fn(),
      },
      socialAccount: {
        findMany: jest.fn(),
        update: jest.fn(),
        updateMany: jest.fn(),
      },
    };

    const module: TestingModule = await Test.createTestingModule({
      providers: [
        ProxyService,
        EncryptionService,
        ProxyAgentService,
        {
          provide: PrismaService,
          useValue: prismaMock,
        },
        {
          provide: ConfigService,
          useValue: {
            get: (key: string, def?: any) => (key === 'ENCRYPTION_KEY' ? 'test_proxy_encryption_secret_32ch' : def),
          },
        },
      ],
    }).compile();

    service = module.get<ProxyService>(ProxyService);
  });

  it('encrypts credentials on createProxy and masks secret in response', async () => {
    prismaMock.proxyProfile.create.mockImplementation(async ({ data }: any) => ({
      id: 'prx-1',
      ...data,
      socialAccounts: [],
      createdAt: new Date(),
      updatedAt: new Date(),
    }));

    const res = await service.createProxy('user-1', {
      raw: 'usr_0082:PUpiafppZ!:23.172.120.194:10000',
      label: 'Cluster-A',
      autoTest: false,
    });

    const createData = prismaMock.proxyProfile.create.mock.calls[0][0].data;
    expect(createData.usernameEncrypted).toBeTruthy();
    expect(createData.usernameEncrypted).not.toBe('usr_0082');
    expect(createData.passwordEncrypted).toBeTruthy();
    expect(createData.passwordEncrypted).not.toBe('PUpiafppZ!');

    expect(res.maskedUrl).toBe('http://***:***@23.172.120.194:10000');
    expect((res as any).passwordEncrypted).toBeUndefined();
    expect(res.maxAccountsPerPlatform).toBe(2);
  });

  it('enforces maxAccountsPerPlatform=2 per platform (allows 2 Threads + 2 FB, blocks 3rd Threads)', async () => {
    prismaMock.proxyProfile.findFirst.mockResolvedValue({
      id: 'prx-1',
      label: 'VN-ISP-01',
      maxAccountsPerPlatform: 2,
      socialAccounts: [
        { id: 't1', platform: 'THREADS' },
        { id: 't2', platform: 'THREADS' },
        { id: 'f1', platform: 'FACEBOOK' },
      ],
    });

    // 2nd Facebook fits cleanly
    await expect(service.checkCapacityForPlatform('u1', 'prx-1', 'FACEBOOK')).resolves.toMatchObject({
      currentCount: 1,
      cap: 2,
    });

    // 3rd Threads is blocked unless forceOverride=true
    await expect(service.checkCapacityForPlatform('u1', 'prx-1', 'THREADS')).rejects.toThrow(BadRequestException);
    await expect(service.checkCapacityForPlatform('u1', 'prx-1', 'THREADS', undefined, true)).resolves.toBeDefined();
  });

  it('autoAssignAccounts distributes 4 Threads + 4 Facebook evenly across 2 proxies (2+2 per proxy)', async () => {
    const proxies = [
      { id: 'prx-1', label: 'VN-1', protocol: 'http', host: '1.1.1.1', port: 8000, maxAccountsPerPlatform: 2, isActive: true, socialAccounts: [] },
      { id: 'prx-2', label: 'VN-2', protocol: 'http', host: '2.2.2.2', port: 8000, maxAccountsPerPlatform: 2, isActive: true, socialAccounts: [] },
    ];
    prismaMock.proxyProfile.findMany.mockResolvedValue(proxies);
    prismaMock.socialAccount.findMany.mockResolvedValue([
      { id: 'th1', platform: 'THREADS', accountName: 'th1' },
      { id: 'th2', platform: 'THREADS', accountName: 'th2' },
      { id: 'th3', platform: 'THREADS', accountName: 'th3' },
      { id: 'th4', platform: 'THREADS', accountName: 'th4' },
      { id: 'fb1', platform: 'FACEBOOK', accountName: 'fb1' },
      { id: 'fb2', platform: 'FACEBOOK', accountName: 'fb2' },
      { id: 'fb3', platform: 'FACEBOOK', accountName: 'fb3' },
      { id: 'fb4', platform: 'FACEBOOK', accountName: 'fb4' },
    ]);
    prismaMock.socialAccount.update.mockResolvedValue({});

    const out = await service.autoAssignAccounts('user-1', { platforms: ['THREADS', 'FACEBOOK'] });
    expect(out.assignedCount).toBe(8);
    expect(out.unassignedCount).toBe(0);

    const byProxy: Record<string, Record<string, number>> = { 'prx-1': {}, 'prx-2': {} };
    for (const a of out.assigned) {
      byProxy[a.proxyId][a.platform] = (byProxy[a.proxyId][a.platform] || 0) + 1;
    }
    expect(byProxy['prx-1']).toEqual({ THREADS: 2, FACEBOOK: 2 });
    expect(byProxy['prx-2']).toEqual({ THREADS: 2, FACEBOOK: 2 });
  });
});
