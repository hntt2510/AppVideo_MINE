import { MiddlewareConsumer, Module, NestModule } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';
import { BullModule } from '@nestjs/bullmq';
import { PrismaModule } from './prisma/prisma.module';
import { StorageModule } from './storage/storage.module';
import { AuthModule } from './auth/auth.module';
import { AuthMiddleware } from './auth/auth.middleware';
import { SettingsModule } from './settings/settings.module';
import { SocialAccountModule } from './social-account/social-account.module';
import { PublishingModule } from './publishing/publishing.module';
import { ContentModule } from './content/content.module';
import { MediaModule } from './media/media.module';
import { DashboardModule } from './dashboard/dashboard.module';
import { HealthModule } from './health/health.module';
import { ProxyModule } from './proxies/proxy.module';
import { InsightsModule } from './insights/insights.module';

function buildRedisConnection(config: ConfigService) {
  const redisUrl = config.get<string>('REDIS_URL');
  if (redisUrl) {
    const parsed = new URL(redisUrl);
    return {
      host: parsed.hostname,
      port: parsed.port ? Number(parsed.port) : 6379,
      ...(parsed.username ? { username: decodeURIComponent(parsed.username) } : {}),
      ...(parsed.password ? { password: decodeURIComponent(parsed.password) } : {}),
      ...(parsed.protocol === 'rediss:' ? { tls: {} } : {}),
    };
  }

  return {
    host: config.get<string>('REDIS_HOST') || config.get<string>('REDISHOST') || 'localhost',
    port: Number(config.get<string>('REDIS_PORT') || config.get<string>('REDISPORT') || 6379),
    ...(config.get<string>('REDIS_USER') || config.get<string>('REDISUSER')
      ? { username: config.get<string>('REDIS_USER') || config.get<string>('REDISUSER') }
      : {}),
    password:
      config.get<string>('REDIS_PASSWORD') ||
      config.get<string>('REDISPASSWORD') ||
      'redis_secure_pass',
  };
}

@Module({
  imports: [
    ConfigModule.forRoot({
      isGlobal: true,
      envFilePath: ['.env', '../.env', '.env.example', '../.env.example'],
    }),
    BullModule.forRootAsync({
      imports: [ConfigModule],
      useFactory: (config: ConfigService) => ({
        connection: buildRedisConnection(config),
      }),
      inject: [ConfigService],
    }),
    PrismaModule,
    StorageModule,
    AuthModule,
    SettingsModule,
    SocialAccountModule,
    PublishingModule,
    ContentModule,
    MediaModule,
    DashboardModule,
    HealthModule,
    ProxyModule,
    InsightsModule,
  ],
})
export class AppModule implements NestModule {
  configure(consumer: MiddlewareConsumer) {
    consumer.apply(AuthMiddleware).forRoutes('*');
  }
}
