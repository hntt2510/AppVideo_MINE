import { Module } from '@nestjs/common';
import { SocialAccountController } from './social-account.controller';
import { SocialAccountService } from './social-account.service';
import { EncryptionService } from '../common/services/encryption.service';
import { ProxyModule } from '../proxies/proxy.module';

@Module({
  imports: [ProxyModule],
  controllers: [SocialAccountController],
  providers: [SocialAccountService, EncryptionService],
  exports: [SocialAccountService],
})
export class SocialAccountModule {}
