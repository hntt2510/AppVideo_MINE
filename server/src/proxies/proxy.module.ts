import { Module } from '@nestjs/common';
import { ProxyController } from './proxy.controller';
import { ProxyService } from './proxy.service';
import { EncryptionService } from '../common/services/encryption.service';

@Module({
  controllers: [ProxyController],
  providers: [ProxyService, EncryptionService],
  exports: [ProxyService],
})
export class ProxyModule {}
