import { BadRequestException, Injectable, NotFoundException } from '@nestjs/common';
import { PrismaService } from '../prisma/prisma.service';
import { EncryptionService } from '../common/services/encryption.service';
import { ProxyAgentService } from '../common/services/proxy-agent.service';

export interface CreateProxyDto {
  raw?: string;
  label?: string;
  protocol?: string;
  host?: string;
  port?: number;
  username?: string;
  password?: string;
  country?: string;
  ispType?: string;
  maxAccountsPerPlatform?: number;
  notes?: string;
  autoTest?: boolean;
}

export interface UpdateProxyDto {
  label?: string;
  protocol?: string;
  host?: string;
  port?: number;
  username?: string;
  password?: string;
  country?: string;
  ispName?: string;
  ispType?: string;
  maxAccountsPerPlatform?: number;
  notes?: string;
  isActive?: boolean;
}

const KNOWN_PLATFORMS = ['THREADS', 'FACEBOOK', 'TIKTOK', 'YOUTUBE'] as const;

@Injectable()
export class ProxyService {
  constructor(
    private readonly prisma: PrismaService,
    private readonly encryptionService: EncryptionService,
    private readonly proxyAgentService: ProxyAgentService,
  ) {}

  formatProxy(proxy: any) {
    if (!proxy) return null;
    const accounts: any[] = Array.isArray(proxy.socialAccounts) ? proxy.socialAccounts : [];
    const usageByPlatform: Record<string, number> = {
      THREADS: 0,
      FACEBOOK: 0,
      TIKTOK: 0,
      YOUTUBE: 0,
    };
    for (const acc of accounts) {
      const p = String(acc.platform || '').toUpperCase();
      usageByPlatform[p] = (usageByPlatform[p] || 0) + 1;
    }

    const { usernameEncrypted, passwordEncrypted, socialAccounts, ...safe } = proxy;
    return {
      ...safe,
      hasAuth: Boolean(usernameEncrypted || passwordEncrypted),
      maskedUrl: this.proxyAgentService.maskProxyUrl(proxy),
      usageByPlatform,
      totalAssigned: accounts.length,
      assignedAccounts: accounts.map((a) => ({
        id: a.id,
        platform: a.platform,
        accountName: a.accountName,
        proxyMode: a.proxyMode || 'PROXY_ALL',
        status: a.status,
      })),
    };
  }

  async listProxies(userId: string) {
    const items = await this.prisma.proxyProfile.findMany({
      where: { userId },
      include: {
        socialAccounts: {
          select: {
            id: true,
            platform: true,
            accountName: true,
            proxyMode: true,
            status: true,
          },
        },
      },
      orderBy: [{ isActive: 'desc' }, { createdAt: 'asc' }],
    });
    return items.map((p) => this.formatProxy(p));
  }

  async getProxyById(userId: string, id: string) {
    const proxy = await this.prisma.proxyProfile.findFirst({
      where: { id, userId },
      include: {
        socialAccounts: {
          select: {
            id: true,
            platform: true,
            accountName: true,
            proxyMode: true,
            status: true,
          },
        },
      },
    });
    if (!proxy) {
      throw new NotFoundException(`Proxy '${id}' not found.`);
    }
    return this.formatProxy(proxy);
  }

  async createProxy(userId: string, dto: CreateProxyDto) {
    await (this.prisma as any).ensureUserExists?.(userId);

    let protocol = String(dto.protocol || 'http').trim().toLowerCase();
    let host = String(dto.host || '').trim();
    let port = Number(dto.port || 0);
    let username = dto.username;
    let password = dto.password;

    if (dto.raw && String(dto.raw).trim()) {
      const parsed = this.proxyAgentService.parseProxyInput(dto.raw, protocol);
      protocol = parsed.protocol;
      host = parsed.host;
      port = parsed.port;
      if (parsed.username !== undefined) username = parsed.username;
      if (parsed.password !== undefined) password = parsed.password;
    }

    if (!host || !Number.isInteger(port) || port < 1 || port > 65535) {
      throw new BadRequestException('Host hoặc Port proxy không hợp lệ (1-65535).');
    }

    const label =
      String(dto.label || '').trim() ||
      `${String(dto.country || '').trim() || 'PRX'}-${host.split('.').slice(-2).join('.')}:${port}`;
    const maxCap = Math.max(1, Math.min(20, Number(dto.maxAccountsPerPlatform || 2)));

    const created = await this.prisma.proxyProfile.create({
      data: {
        userId,
        label,
        protocol,
        host,
        port,
        usernameEncrypted: username ? this.encryptionService.encrypt(String(username)) : null,
        passwordEncrypted: password ? this.encryptionService.encrypt(String(password)) : null,
        country: dto.country ? String(dto.country).trim() : null,
        ispType: String(dto.ispType || 'residential_isp').trim() || 'residential_isp',
        maxAccountsPerPlatform: maxCap,
        notes: dto.notes ? String(dto.notes).trim() : null,
        isActive: true,
      },
      include: { socialAccounts: true },
    });

    if (dto.autoTest === true) {
      return this.testAndUpdateProxy(userId, created.id);
    }
    return this.formatProxy(created);
  }

  async bulkImportProxies(
    userId: string,
    payload: {
      lines: string[];
      defaultProtocol?: string;
      ispType?: string;
      maxAccountsPerPlatform?: number;
      labelPrefix?: string;
    },
  ) {
    await (this.prisma as any).ensureUserExists?.(userId);
    const lines = Array.isArray(payload?.lines) ? payload.lines : [];
    const existing = await this.prisma.proxyProfile.findMany({
      where: { userId },
      select: { protocol: true, host: true, port: true },
    });
    const seen = new Set(existing.map((e) => `${e.protocol}://${e.host}:${e.port}`));

    const created: any[] = [];
    const skipped: string[] = [];
    const errors: { line: string; error: string }[] = [];
    const prefix = String(payload?.labelPrefix || 'Proxy').trim();
    const defProto = String(payload?.defaultProtocol || 'http').trim().toLowerCase();

    for (let i = 0; i < lines.length; i++) {
      const line = String(lines[i] || '').trim();
      if (!line || line.startsWith('#')) continue;
      try {
        const parsed = this.proxyAgentService.parseProxyInput(line, defProto);
        const key = `${parsed.protocol}://${parsed.host}:${parsed.port}`;
        if (seen.has(key)) {
          skipped.push(line);
          continue;
        }
        seen.add(key);
        const item = await this.createProxy(userId, {
          protocol: parsed.protocol,
          host: parsed.host,
          port: parsed.port,
          username: parsed.username,
          password: parsed.password,
          label: `${prefix}-${existing.length + created.length + 1}`,
          ispType: payload?.ispType || 'residential_isp',
          maxAccountsPerPlatform: payload?.maxAccountsPerPlatform || 2,
          autoTest: false,
        });
        created.push(item);
      } catch (err: any) {
        errors.push({ line, error: err?.message || 'Parse error' });
      }
    }

    return {
      createdCount: created.length,
      skippedCount: skipped.length,
      errorCount: errors.length,
      created,
      skipped,
      errors,
    };
  }

  async updateProxy(userId: string, id: string, dto: UpdateProxyDto) {
    const existing = await this.prisma.proxyProfile.findFirst({ where: { id, userId } });
    if (!existing) {
      throw new NotFoundException(`Proxy '${id}' not found.`);
    }

    const data: Record<string, any> = {};
    if (dto.label !== undefined) data.label = String(dto.label).trim() || existing.label;
    if (dto.protocol !== undefined) data.protocol = String(dto.protocol).trim().toLowerCase();
    if (dto.host !== undefined) data.host = String(dto.host).trim();
    if (dto.port !== undefined) {
      const port = Number(dto.port);
      if (!Number.isInteger(port) || port < 1 || port > 65535) {
        throw new BadRequestException('Port proxy không hợp lệ (1-65535).');
      }
      data.port = port;
    }
    if (dto.username !== undefined) {
      data.usernameEncrypted = dto.username ? this.encryptionService.encrypt(String(dto.username)) : null;
    }
    if (dto.password !== undefined) {
      data.passwordEncrypted = dto.password ? this.encryptionService.encrypt(String(dto.password)) : null;
    }
    if (dto.country !== undefined) data.country = dto.country ? String(dto.country).trim() : null;
    if (dto.ispName !== undefined) data.ispName = dto.ispName ? String(dto.ispName).trim() : null;
    if (dto.ispType !== undefined) data.ispType = String(dto.ispType || 'residential_isp').trim();
    if (dto.maxAccountsPerPlatform !== undefined) {
      data.maxAccountsPerPlatform = Math.max(1, Math.min(20, Number(dto.maxAccountsPerPlatform || 2)));
    }
    if (dto.notes !== undefined) data.notes = dto.notes ? String(dto.notes).trim() : null;
    if (dto.isActive !== undefined) data.isActive = Boolean(dto.isActive);

    const updated = await this.prisma.proxyProfile.update({
      where: { id },
      data,
      include: {
        socialAccounts: {
          select: { id: true, platform: true, accountName: true, proxyMode: true, status: true },
        },
      },
    });
    return this.formatProxy(updated);
  }

  async deleteProxy(userId: string, id: string) {
    const existing = await this.prisma.proxyProfile.findFirst({ where: { id, userId } });
    if (!existing) {
      throw new NotFoundException(`Proxy '${id}' not found.`);
    }

    await this.prisma.socialAccount.updateMany({
      where: { userId, proxyId: id },
      data: { proxyId: null, proxyMode: 'DIRECT' },
    });

    await this.prisma.proxyProfile.delete({ where: { id } });
    return { deleted: true, id };
  }

  async testAndUpdateProxy(userId: string, id: string) {
    const existing = await this.prisma.proxyProfile.findFirst({
      where: { id, userId },
      include: {
        socialAccounts: {
          select: { id: true, platform: true, accountName: true, proxyMode: true, status: true },
        },
      },
    });
    if (!existing) {
      throw new NotFoundException(`Proxy '${id}' not found.`);
    }

    const res = await this.proxyAgentService.testProxy(existing);
    const updated = await this.prisma.proxyProfile.update({
      where: { id },
      data: {
        lastCheckedAt: new Date(),
        lastCheckStatus: res.ok ? 'ok' : 'error',
        lastResolvedIp: res.resolvedIp || existing.lastResolvedIp || null,
        lastLatencyMs: res.latencyMs ?? null,
        lastError: res.ok ? null : (res.error || 'Connection test failed').slice(0, 400),
        ...(res.country ? { country: res.country } : {}),
        ...(res.ispName ? { ispName: res.ispName } : {}),
      },
      include: {
        socialAccounts: {
          select: { id: true, platform: true, accountName: true, proxyMode: true, status: true },
        },
      },
    });

    return {
      ...this.formatProxy(updated),
      testResult: res,
    };
  }

  async checkCapacityForPlatform(
    userId: string,
    proxyId: string,
    platform: string,
    excludeAccountId?: string,
    forceOverride: boolean = false,
  ) {
    const proxy = await this.prisma.proxyProfile.findFirst({
      where: { id: proxyId, userId },
      include: {
        socialAccounts: {
          select: { id: true, platform: true },
        },
      },
    });
    if (!proxy) {
      throw new NotFoundException(`Proxy '${proxyId}' không tồn tại.`);
    }
    const platUpper = String(platform || '').toUpperCase();
    const currentCount = (proxy.socialAccounts || []).filter(
      (a) => String(a.platform || '').toUpperCase() === platUpper && a.id !== excludeAccountId,
    ).length;
    const cap = Math.max(1, Number(proxy.maxAccountsPerPlatform || 2));
    if (!forceOverride && currentCount >= cap) {
      throw new BadRequestException(
        `Proxy '${proxy.label}' đã đủ giới hạn ${currentCount}/${cap} tài khoản ${platUpper}. Hãy chọn proxy khác (hoặc bật Ghi đè giới hạn).`,
      );
    }
    return { proxy, currentCount, cap };
  }

  async autoAssignAccounts(
    userId: string,
    options?: {
      platforms?: string[];
      accountIds?: string[];
      overwriteExisting?: boolean;
    },
  ) {
    const targetPlatforms = (options?.platforms?.length
      ? options.platforms
      : [...KNOWN_PLATFORMS]
    ).map((p) => String(p).toUpperCase());
    const overwrite = Boolean(options?.overwriteExisting);

    const proxies = await this.prisma.proxyProfile.findMany({
      where: { userId, isActive: true },
      include: {
        socialAccounts: {
          select: { id: true, platform: true },
        },
      },
      orderBy: { createdAt: 'asc' },
    });

    if (!proxies.length) {
      throw new BadRequestException('Chưa có Proxy nào đang hoạt động để chia tự động.');
    }

    const whereAcc: Record<string, any> = {
      userId,
      platform: { in: targetPlatforms },
    };
    if (options?.accountIds?.length) {
      whereAcc.id = { in: options.accountIds };
    }
    if (!overwrite) {
      whereAcc.OR = [{ proxyId: null }, { proxyMode: 'DIRECT' }];
    }

    const accounts = await this.prisma.socialAccount.findMany({
      where: whereAcc,
      orderBy: [{ platform: 'asc' }, { createdAt: 'asc' }],
    });

    // Build live per-platform slot counts for each proxy
    const counts = new Map<string, Record<string, number>>();
    for (const pr of proxies) {
      const map: Record<string, number> = {};
      for (const acc of pr.socialAccounts || []) {
        const plat = String(acc.platform || '').toUpperCase();
        map[plat] = (map[plat] || 0) + 1;
      }
      counts.set(pr.id, map);
    }

    const assigned: { accountId: string; accountName: string; platform: string; proxyId: string; proxyLabel: string }[] = [];
    const unassigned: { accountId: string; accountName: string; platform: string; reason: string }[] = [];

    for (const acc of accounts) {
      const plat = String(acc.platform || '').toUpperCase();
      // Pick the active proxy with lowest usage on this platform strictly below cap
      let bestProxy: any = null;
      let bestCount = Number.POSITIVE_INFINITY;
      for (const pr of proxies) {
        const cap = Math.max(1, Number(pr.maxAccountsPerPlatform || 2));
        const used = counts.get(pr.id)?.[plat] || 0;
        if (used < cap && used < bestCount) {
          bestCount = used;
          bestProxy = pr;
        }
      }

      if (!bestProxy) {
        unassigned.push({
          accountId: acc.id,
          accountName: acc.accountName,
          platform: plat,
          reason: `Tất cả proxy đang bật đã đạt trần ${plat} (${proxies[0]?.maxAccountsPerPlatform || 2} acc/proxy).`,
        });
        continue;
      }

      await this.prisma.socialAccount.update({
        where: { id: acc.id },
        data: { proxyId: bestProxy.id, proxyMode: 'PROXY_ALL' },
      });

      const curMap = counts.get(bestProxy.id)!;
      curMap[plat] = (curMap[plat] || 0) + 1;
      assigned.push({
        accountId: acc.id,
        accountName: acc.accountName,
        platform: plat,
        proxyId: bestProxy.id,
        proxyLabel: bestProxy.label,
      });
    }

    return {
      assignedCount: assigned.length,
      unassignedCount: unassigned.length,
      assigned,
      unassigned,
      proxies: await this.listProxies(userId),
    };
  }
}
