import { Module } from '@nestjs/common';
import { HttpModule } from '@nestjs/axios';
import { PrismaModule } from '../prisma/prisma.module';
import { RedisModule } from '../redis/redis.module';
import { FreeswitchModule } from '../freeswitch/freeswitch.module';
import { TranscriptionClientService } from './transcription-client.service';
import { TranscriptionInternalGuard } from './transcription-internal.guard';
import { InternalServiceGuard } from '../auth/guards/internal-service.guard';
import { InternalTranscriptionController } from './internal-transcription.controller';

@Module({
    imports: [PrismaModule, HttpModule, RedisModule, FreeswitchModule],
    controllers: [InternalTranscriptionController],
    providers: [TranscriptionClientService, TranscriptionInternalGuard, InternalServiceGuard],
    exports: [TranscriptionClientService, TranscriptionInternalGuard],
})
export class TranscriptionModule { }
