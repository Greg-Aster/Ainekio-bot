#include "servo_feedback.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>

static ainekio_p4_feedback_snapshot_t sample;
void ainekio_p4_feedback_snapshot(ainekio_p4_feedback_snapshot_t *out){*out=sample;}
static bool arrived(const ainekio_p4_joint_config_t *mapping,const uint16_t *targets,
    int64_t since,uint16_t *remaining)
{
    return ainekio_p4_feedback_check(mapping,targets,since,remaining) && !*remaining;
}
int main(void)
{
    ainekio_feedback_defaults(&sample.config);
    sample.config.enabled=sample.initialized=true;
    sample.valid_mask=0xffff;
    ainekio_p4_joint_config_t mapping[12];uint16_t targets[12],waiting;
    for(unsigned j=0;j<12;j++) {
        /* Reverse PCA order and rotate mux order independently. Alternating
         * horns and potentiometers have independently reversed directions. */
        mapping[j]=(ainekio_p4_joint_config_t){.channel=11-j,.invert=j%2,
            .home_us=1500,.home_cd=1000,.us_per_degree=10};
        unsigned c=(j+3)%16;
        sample.config.joint[j]=(ainekio_feedback_joint_t){.channel=c,.points=7,
            .point={{j%2?3500:500,500},{2000,1500},{j%2?500:3500,2500}}};
        sample.raw[c]=j%2?1850:2150;sample.sampled_us[c]=1001;
        sample.filtered_raw[c]=sample.raw[c];sample.velocity_raw_s[c]=30;
        targets[11-j]=1600;
    }
    assert(ainekio_feedback_config_valid(&sample.config));
    ainekio_v2_frame_t frame={0};
    assert(ainekio_p4_feedback_frame(mapping,&frame));
    for(unsigned j=0;j<12;j++)assert(fabs(frame.position[j]-(j%2?0:2000))<1e-6);
    for(unsigned j=0;j<12;j++)assert(fabs(frame.velocity[j]-200)<1e-6);
    /* Compact telemetry uses the same position/velocity owner and follows
     * mux/PCA remapping independently. Zero output is unknown, not home. */
    ainekio_p4_feedback_observation_t observation;
    sample.scan=27;sample.scan_us=18000;sample.revision=9;
    for(unsigned j=0;j<12;j++)sample.sampled_us[sample.config.joint[j].channel]=1001+j;
    targets[mapping[0].channel]=1400; /* Below home: preserve signed subtraction. */
    ainekio_p4_feedback_observe(&sample,mapping,targets,&observation);
    assert(observation.usable_mask==4095 && observation.commanded_mask==4095);
    assert(observation.scan==27 && observation.revision==9 && observation.scan_us==18000);
    assert(observation.commanded.position[0]==0);
    for(unsigned j=0;j<12;j++) {
        assert(observation.measured.position[j]==frame.position[j]);
        assert(observation.measured.velocity[j]==frame.velocity[j]);
        assert(observation.sampled_us[j]==1001+j);
    }
    const unsigned observed_channel=sample.config.joint[4].channel;
    sample.raw[observed_channel]=sample.filtered_raw[observed_channel]=400;
    sample.millivolts[observed_channel]=286;
    ainekio_p4_feedback_observe(&sample,mapping,targets,&observation);
    assert(!(observation.usable_mask&(1U<<4)));
    assert(observation.health.below_calibration&(1U<<4));
    assert(fabs(observation.measured.position[4]+9666.6666667)<.01);
    assert(observation.raw_adc[4]==400 && observation.signal_millivolts[4]==286);
    assert(!ainekio_p4_feedback_frame(mapping,&frame));
    /* MicroDuck walk feedback gates per-channel strictly on calibrated range:
     * in-range channels report shaft position/velocity, while out-of-range or
     * clipped channels retain the caller's commanded ramp state without rail extrapolation. */
    ainekio_v2_frame_t walk_frame={0};
    for(unsigned j=0;j<12;j++) {
        walk_frame.position[j]=-580.f-(float)j*10.f;
        walk_frame.velocity[j]=-25.f-(float)j;
    }
    const unsigned above_ch=sample.config.joint[7].channel;
    const unsigned clip_ch=sample.config.joint[9].channel;
    const uint16_t saved_above_raw=sample.raw[above_ch];
    const float saved_above_flt=sample.filtered_raw[above_ch];
    const float saved_above_vel=sample.velocity_raw_s[above_ch];
    const uint16_t saved_clip_raw=sample.raw[clip_ch];
    sample.raw[above_ch]=3900;sample.filtered_raw[above_ch]=3900.f;sample.velocity_raw_s[above_ch]=9000.f;
    sample.raw[clip_ch]=4095;
    ainekio_p4_feedback_walk_frame(mapping,&walk_frame);
    for(unsigned j=0;j<12;j++) {
        if(j==4 || j==7 || j==9) {
            assert(fabs(walk_frame.position[j]-(-580.f-(float)j*10.f))<1e-5);
            assert(fabs(walk_frame.velocity[j]-(-25.f-(float)j))<1e-5);
        } else {
            assert(fabs(walk_frame.position[j]-(j%2?0.f:2000.f))<1e-5);
            assert(fabs(walk_frame.velocity[j]-200.f)<1e-5);
        }
    }
    sample.raw[above_ch]=saved_above_raw;sample.filtered_raw[above_ch]=saved_above_flt;
    sample.velocity_raw_s[above_ch]=saved_above_vel;
    sample.raw[clip_ch]=saved_clip_raw;
    sample.raw[observed_channel]=sample.filtered_raw[observed_channel]=2150;
    targets[mapping[0].channel]=0;
    sample.raw[sample.config.joint[1].channel]=4095;
    ainekio_p4_feedback_observe(&sample,mapping,targets,&observation);
    assert(observation.commanded_mask==4094 && observation.usable_mask==4093);
    assert(observation.health.clipped==2);
    sample.raw[sample.config.joint[1].channel]=1850;
    targets[mapping[0].channel]=1600;
    for(unsigned j=0;j<12;j++)sample.sampled_us[sample.config.joint[j].channel]=1001;
    /* Arrival and level feedback use the same filtered shaft position. Raw
     * calibration capture remains independent. */
    sample.filtered_raw[sample.config.joint[0].channel]+=15;
    assert(ainekio_p4_feedback_frame(mapping,&frame));
    assert(fabs(frame.position[0]-2100)<1e-6);
    assert(arrived(mapping,targets,1000,&waiting)&&!waiting);
    /* Verification compares measured pulse equivalents directly with each
     * output's target; mirrored model angles do not become trajectory inputs. */
    assert(ainekio_p4_feedback_check(mapping,targets,1000,&waiting));
    assert(!waiting);
    /* A foot checkpoint uses the installed PCA/mux mapping and ignores other
     * legs. A stale or short joint on the moving leg still prevents arrival. */
    uint16_t foot_targets[12]={0};
    for(unsigned j=6;j<9;j++)foot_targets[mapping[j].channel]=1600;
    const unsigned support=sample.config.joint[0].channel;
    sample.sampled_us[support]=1000;
    assert(arrived(mapping,foot_targets,1000,&waiting));
    const unsigned moving=sample.config.joint[7].channel;
    sample.sampled_us[moving]=1000;
    assert(!arrived(mapping,foot_targets,1000,&waiting) && waiting==(1U<<7));
    sample.sampled_us[moving]=1001;
    foot_targets[mapping[7].channel]=1750;
    assert(!arrived(mapping,foot_targets,1000,&waiting) && waiting==(1U<<7));
    sample.sampled_us[support]=1001;
    /* A physically wrong target, not the command receipt, controls arrival. */
    targets[mapping[4].channel]=1700;
    assert(ainekio_p4_feedback_check(mapping,targets,1000,&waiting));assert(waiting==(1U<<4));
    sample.config.tolerance_us=400;
    assert(!arrived(mapping,targets,1000,&waiting));
    sample.config.arrival_tolerance_us=100;
    assert(arrived(mapping,targets,1000,&waiting));
    sample.config.tolerance_us=30;sample.config.arrival_tolerance_us=30;targets[mapping[4].channel]=1600;
    sample.sampled_us[sample.config.joint[5].channel]=1000;
    assert(!arrived(mapping,targets,1000,&waiting));assert(waiting==(1U<<5));
    sample.sampled_us[sample.config.joint[5].channel]=1001;
    sample.valid_mask&=~(1U<<sample.config.joint[2].channel);
    assert(!arrived(mapping,targets,1000,&waiting));assert(waiting==(1U<<2));
    assert(!ainekio_p4_feedback_frame(mapping,&frame));
    targets[mapping[2].channel]=0; /* Startup's uncommanded shoulders do not hold a fold. */
    assert(arrived(mapping,targets,1000,&waiting));
    sample.valid_mask=0xffff;sample.config.stand_enabled=false;sample.config.jam_enabled=true;
    sample.config.no_progress_ms=1000;sample.config.progress_us=5;
    ainekio_p4_feedback_progress_t progress={0};
    for(unsigned j=0;j<12;j++)targets[mapping[j].channel]=2200;
    for(unsigned n=1;n<=120;n++) {
        for(unsigned j=0;j<12;j++) {
            unsigned c=sample.config.joint[j].channel;
            sample.sampled_us[c]=1000000+n*20000;
            /* Joint 4 is stuck with oscillating noise, joint 7 makes slow
             * steady progress; remaining joints have already reached target. */
            const double pulse=j==4 ? 1600+(n%2?2:-2) : j==7 ? 1600+n*.2 : 2200;
            sample.filtered_raw[c]=2000+(j%2?-1:1)*(pulse-1500)*1.5;
        }
        uint16_t mask=ainekio_p4_feedback_stalled(&progress,mapping,targets);
        assert(mask==(n==51?(1U<<4):0));
    }
    /* A genuine new high-water mark starts a new episode; static noise and
     * repeated samples cannot repeatedly restart model recovery. */
    const unsigned stuck=sample.config.joint[4].channel;
    sample.filtered_raw[stuck]=2000+(1610-1500)*1.5;
    sample.sampled_us[stuck]+=20000;
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    sample.sampled_us[stuck]+=1000000;
    assert(ainekio_p4_feedback_stalled(&progress,mapping,targets)==(1U<<4));
    sample.sampled_us[stuck]+=20000;
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    /* Jam-only mode above detects blocked travel without coordinating targets.
     * Conversely, measured coordination alone must never release outputs. */
    sample.config.jam_enabled=false;sample.config.stand_enabled=true;
    for(unsigned j=0;j<12;j++)sample.sampled_us[sample.config.joint[j].channel]+=2000000;
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    assert(!arrived(mapping,targets,1000,&waiting));
    assert(waiting&(1U<<4));
    for(unsigned j=0;j<12;j++)assert(!progress.joint[j].progress_at);
    sample.config.jam_enabled=true;
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    /* No new observation, disabled outputs and missing input cannot prove a stall. */
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    sample.valid_mask&=~(1U<<sample.config.joint[4].channel);
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    targets[mapping[4].channel]=0;
    sample.valid_mask=0xffff;
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    sample.config.no_progress_ms=0;
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    sample.config.enabled=false;
    assert(!arrived(mapping,targets,1000,&waiting));
    /* With jam protection off, there is no continuous non-progress tracking.
     * Final verification uses only arrival tolerance, independently of jam settings. */
    sample.config.enabled=sample.config.stand_enabled=true;sample.config.jam_enabled=false;
    sample.config.arrival_tolerance_us=30;sample.config.tolerance_us=400;
    sample.config.no_progress_ms=1000;progress=(ainekio_p4_feedback_progress_t){0};
    for(unsigned j=0;j<12;j++) {
        unsigned c=sample.config.joint[j].channel;
        targets[mapping[j].channel]=1800;
        sample.filtered_raw[c]=2000+(j%2?-1:1)*100*1.5; /* 1600 us, 200 us short */
    }
    for(unsigned n=0;n<=60;n++) {
        for(unsigned j=0;j<12;j++)sample.sampled_us[sample.config.joint[j].channel]=10000000+n*20000;
        assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    }
    for(unsigned j=0;j<12;j++)assert(!progress.joint[j].progress_at);
    assert(!arrived(mapping,targets,1000,&waiting));
    for(unsigned j=0;j<12;j++) {
        unsigned c=sample.config.joint[j].channel;
        sample.filtered_raw[c]=2000+(j%2?-1:1)*300*1.5;
        sample.sampled_us[c]+=20000;
    }
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    assert(arrived(mapping,targets,1000,&waiting));
    /* The same observer can consume only completed-pass observations. Its
     * no-progress window remains elapsed seconds, not a count of passes. */
    sample.config.jam_enabled=true;sample.config.no_progress_ms=3000;
    sample.config.tolerance_us=200;sample.config.progress_us=15;
    progress=(ainekio_p4_feedback_progress_t){0};
    const int64_t pass_times[]={20000000,20100000,21000000,22990000,23000000};
    for(unsigned n=0;n<5;n++) {
        for(unsigned j=0;j<12;j++) {
            const unsigned c=sample.config.joint[j].channel;
            targets[mapping[j].channel]=2200;
            const double pulse=j==4?1600:2200;
            sample.filtered_raw[c]=2000+(j%2?-1:1)*(pulse-1500)*1.5;
            sample.sampled_us[c]=pass_times[n];
        }
        const uint16_t stalled=ainekio_p4_feedback_stalled(&progress,mapping,targets);
        assert(stalled==(n==4?(1U<<4):0));
    }
    /* Signals outside [500, 2800] us report calibration-range health faults,
     * remain excluded from balance frames, and clear jam progress without tripping. */
    ainekio_p4_feedback_snapshot_t healthy=sample;
    for(unsigned j=0;j<12;j++) {
        unsigned c=sample.config.joint[j].channel;
        sample.raw[c]=sample.filtered_raw[c]=100;
        sample.sampled_us[c]+=4000000;
    }
    ainekio_p4_feedback_health_t health;ainekio_p4_feedback_health(&sample,&health);
    assert(health.calibrated==0xfff && health.below_calibration==0xfff);
    assert(!health.unavailable && !health.clipped && !health.above_calibration);
    assert(!ainekio_p4_feedback_frame(mapping,&frame));
    assert(!arrived(mapping,targets,1000,&waiting) && waiting==0xfff);
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    for(unsigned j=0;j<12;j++)assert(!progress.joint[j].progress_at);
    for(unsigned j=0;j<12;j++) {
        unsigned c=sample.config.joint[j].channel;
        sample.raw[c]=0;
        sample.sampled_us[c]+=20000;
    }
    assert(!ainekio_p4_feedback_stalled(&progress,mapping,targets));
    for(unsigned j=0;j<12;j++)assert(!progress.joint[j].progress_at);
    sample=healthy;
    sample.raw[sample.config.joint[0].channel]=4095;
    sample.valid_mask&=~(1U<<sample.config.joint[1].channel);
    ainekio_p4_feedback_health(&sample,&health);
    assert(health.clipped==1 && health.above_calibration==1 && health.unavailable==2);
    sample=healthy;ainekio_p4_feedback_health(&sample,&health);
    assert(!(health.unavailable|health.clipped|health.below_calibration|health.above_calibration));
    assert(ainekio_p4_feedback_frame(mapping,&frame));
    /* Reproduce the live Wave endpoint: command 500 us, raw 254 against a
     * calibration endpoint at raw 258, filtered equivalent about 495 us. */
    sample.config.arrival_tolerance_us=30;
    for(unsigned j=0;j<12;j++) {
        double pulse;bool in_range;
        assert(ainekio_feedback_position(&sample.config.joint[j],
            sample.filtered_raw[sample.config.joint[j].channel],&pulse,&in_range));
        targets[mapping[j].channel]=(uint16_t)lround(pulse);
    }
    const unsigned c=sample.config.joint[4].channel;
    sample.config.joint[4].point[0]=(ainekio_feedback_point_t){258,500};
    sample.config.joint[4].point[1]=(ainekio_feedback_point_t){1754,1650};
    sample.config.joint[4].point[2]=(ainekio_feedback_point_t){3266,2800};
    targets[mapping[4].channel]=500;
    sample.raw[c]=254;sample.filtered_raw[c]=251.180862F;
    assert(arrived(mapping,targets,1000,&waiting));
    ainekio_p4_feedback_health(&sample,&health);assert(health.below_calibration==(1U<<4));
    assert(!ainekio_p4_feedback_frame(mapping,&frame)); /* No extrapolated balance input. */
    targets[mapping[4].channel]=600;
    assert(!arrived(mapping,targets,1000,&waiting) && waiting==(1U<<4));
    targets[mapping[4].channel]=500;
    sample.raw[c]=sample.filtered_raw[c]=100;
    assert(!arrived(mapping,targets,1000,&waiting)); /* Actual target error remains. */
    sample.raw[c]=254;sample.filtered_raw[c]=251.180862F;sample.sampled_us[c]=1000;
    assert(!arrived(mapping,targets,1000,&waiting));
    sample.sampled_us[c]=1001;sample.raw[c]=0;
    assert(!arrived(mapping,targets,1000,&waiting));
    /* Both endpoints and either ADC direction have the same tolerance. */
    for(unsigned reverse=0;reverse<2;reverse++)for(unsigned upper=0;upper<2;upper++) {
        sample.config.joint[4].point[0]=(ainekio_feedback_point_t){reverse?3500:500,500};
        sample.config.joint[4].point[1]=(ainekio_feedback_point_t){2000,1500};
        sample.config.joint[4].point[2]=(ainekio_feedback_point_t){reverse?500:3500,2500};
        const int end=sample.config.joint[4].point[upper?2:0].raw;
        const int sign=end>2000?1:-1;
        targets[mapping[4].channel]=upper?2500:500;
        sample.raw[c]=end+sign*4;sample.filtered_raw[c]=end+sign*7;
        assert(arrived(mapping,targets,1000,&waiting));
    }
    /* 1. Zero false positives under 6.5 deg static gravity sag for 60 s and
     * under oscillating 50 Hz walk_target trajectories with reversals. */
    sample=healthy;
    sample.config.enabled=sample.config.jam_enabled=true;
    sample.config.tolerance_us=30;sample.config.no_progress_ms=1000;sample.config.progress_us=5;
    progress=(ainekio_p4_feedback_progress_t){0};
    ainekio_p4_feedback_thermal_t thermal={0};
    ainekio_feedback_filter_t filters[16]={0};
    int64_t sim_us=50000000;
    for(unsigned j=0;j<12;j++) {
        mapping[j].us_per_degree=11.111111f;
        sample.config.joint[j].point[0]=(ainekio_feedback_point_t){300,500};
        sample.config.joint[j].point[1]=(ainekio_feedback_point_t){1900,1650};
        sample.config.joint[j].point[2]=(ainekio_feedback_point_t){3500,2800};
        targets[mapping[j].channel]=1650;
    }
    for(unsigned step=0;step<3000;step++) {
        sim_us+=20000;
        for(unsigned j=0;j<12;j++) {
            const unsigned ch=sample.config.joint[j].channel;
            /* 6.5 deg sag = 72.22 us below 1650 us target, with ADC jitter. */
            const double pulse_us=1650.0-72.22+((step+j)%2?1.5:-1.5);
            const double raw_f=300.0+(pulse_us-500.0)*(1600.0/1150.0);
            sample.raw[ch]=(uint16_t)lround(raw_f);
            sample.sampled_us[ch]=sim_us;
            ainekio_feedback_filter_update(&filters[ch],sample.raw[ch],sim_us);
            sample.filtered_raw[ch]=(float)filters[ch].position;
            sample.velocity_raw_s[ch]=(float)filters[ch].velocity;
        }
        assert(ainekio_p4_feedback_stalled(&progress,mapping,targets)==0);
        assert(ainekio_p4_feedback_thermal_step(&thermal,mapping,targets,true,(uint64_t)sim_us)==0);
        for(unsigned j=0;j<12;j++)assert(thermal.thermal_load[j]==0.0f);
    }
    /* Oscillating 50 Hz walk_target trajectory with 90 us dynamic load lag
     * (staying on one side of target across reversals) for 60 simulated seconds. */
    progress=(ainekio_p4_feedback_progress_t){0};
    thermal=(ainekio_p4_feedback_thermal_t){0};
    double sim_pos_us[12];
    for(unsigned j=0;j<12;j++)sim_pos_us[j]=1650.0;
    for(unsigned step=0;step<3000;step++) {
        sim_us+=20000;
        const double t=step*0.02;
        for(unsigned j=0;j<12;j++) {
            const unsigned ch=sample.config.joint[j].channel;
            const double phase=6.283185307179586*1.25*t+j*0.5;
            const double cmd=1650.0+220.0*sin(phase);
            targets[mapping[j].channel]=(uint16_t)lround(cmd);
            /* Loaded plant lags and sags by 55 us, never hitting exact peaks. */
            const double desired=cmd-55.0;
            sim_pos_us[j]+=(desired-sim_pos_us[j])*0.35;
            const double raw_f=300.0+(sim_pos_us[j]-500.0)*(1600.0/1150.0);
            sample.raw[ch]=(uint16_t)lround(raw_f);
            sample.sampled_us[ch]=sim_us;
            ainekio_feedback_filter_update(&filters[ch],sample.raw[ch],sim_us);
            sample.filtered_raw[ch]=(float)filters[ch].position;
            sample.velocity_raw_s[ch]=(float)filters[ch].velocity;
        }
        assert(ainekio_p4_feedback_stalled(&progress,mapping,targets)==0);
        assert(ainekio_p4_feedback_thermal_step(&thermal,mapping,targets,true,(uint64_t)sim_us)==0);
    }

    /* 2. Out-of-calibration signals (above_calibration during lay_down fold on
     * joint 4 and below_calibration on joint 11) report health faults, cool
     * thermal load, and never trip stall or thermal cutoff. */
    progress=(ainekio_p4_feedback_progress_t){0};
    thermal=(ainekio_p4_feedback_thermal_t){0};
    thermal.thermal_load[4]=0.60f;
    thermal.thermal_load[11]=0.60f;
    for(unsigned j=0;j<12;j++) {
        mapping[j].us_per_degree=6.0f;
        targets[mapping[j].channel]=1650;
        const unsigned ch=sample.config.joint[j].channel;
        sample.raw[ch]=1900;sample.filtered_raw[ch]=1900.f;sample.velocity_raw_s[ch]=0.f;
    }
    const unsigned fold_ch=sample.config.joint[4].channel;
    const unsigned low_ch=sample.config.joint[11].channel;
    targets[mapping[4].channel]=2950;
    targets[mapping[11].channel]=1650;
    sample.raw[fold_ch]=3900;
    sample.raw[low_ch]=203;
    filters[fold_ch]=(ainekio_feedback_filter_t){0};
    filters[low_ch]=(ainekio_feedback_filter_t){0};
    ainekio_feedback_filter_update(&filters[fold_ch],sample.raw[fold_ch],sim_us);
    ainekio_feedback_filter_update(&filters[low_ch],sample.raw[low_ch],sim_us);
    sample.filtered_raw[fold_ch]=(float)filters[fold_ch].position;
    sample.filtered_raw[low_ch]=(float)filters[low_ch].position;
    ainekio_p4_feedback_health(&sample,&health);
    assert(health.above_calibration==(1U<<4));
    assert(health.below_calibration==(1U<<11));
    for(unsigned step=1;step<=750;step++) {
        sim_us+=20000;
        for(unsigned j=0;j<12;j++) {
            sample.sampled_us[sample.config.joint[j].channel]=sim_us;
        }
        ainekio_feedback_filter_update(&filters[fold_ch],sample.raw[fold_ch],sim_us);
        ainekio_feedback_filter_update(&filters[low_ch],sample.raw[low_ch],sim_us);
        sample.filtered_raw[fold_ch]=(float)filters[fold_ch].position;
        sample.velocity_raw_s[fold_ch]=(float)filters[fold_ch].velocity;
        sample.filtered_raw[low_ch]=(float)filters[low_ch].position;
        sample.velocity_raw_s[low_ch]=(float)filters[low_ch].velocity;
        assert(ainekio_p4_feedback_stalled(&progress,mapping,targets)==0);
        assert(ainekio_p4_feedback_thermal_step(&thermal,mapping,targets,true,(uint64_t)sim_us)==0);
    }
    assert(thermal.thermal_load[4]==0.0f && thermal.thermal_load[11]==0.0f);

    /* 3. Genuine mechanical jam inside calibrated [500, 2800] us range:
     * jammed at 610 us while commanded to 500 us trips stall observation and
     * thermal cutoff in ~8-10 seconds. */
    progress=(ainekio_p4_feedback_progress_t){0};
    thermal=(ainekio_p4_feedback_thermal_t){0};
    for(unsigned j=0;j<12;j++) {
        mapping[j].us_per_degree=6.0f;
        targets[mapping[j].channel]=1650;
        const unsigned ch=sample.config.joint[j].channel;
        sample.raw[ch]=1900;sample.filtered_raw[ch]=1900.f;sample.velocity_raw_s[ch]=0.f;
    }
    targets[mapping[3].channel]=500;
    const unsigned jam_ch=sample.config.joint[3].channel;
    const double jam_raw=300.0+(610.0-500.0)*(1600.0/1150.0);
    sample.raw[jam_ch]=(uint16_t)lround(jam_raw);
    filters[jam_ch]=(ainekio_feedback_filter_t){0};
    ainekio_feedback_filter_update(&filters[jam_ch],sample.raw[jam_ch],sim_us);
    sample.filtered_raw[jam_ch]=(float)filters[jam_ch].position;
    sample.velocity_raw_s[jam_ch]=0.f;
    ainekio_p4_feedback_health(&sample,&health);
    assert(!health.below_calibration && !health.above_calibration);
    bool stall_seen=false;
    unsigned trip_step=0;
    for(unsigned step=1;step<=600;step++) {
        sim_us+=20000;
        for(unsigned j=0;j<12;j++) {
            const unsigned ch=sample.config.joint[j].channel;
            sample.sampled_us[ch]=sim_us;
        }
        ainekio_feedback_filter_update(&filters[jam_ch],sample.raw[jam_ch],sim_us);
        sample.filtered_raw[jam_ch]=(float)filters[jam_ch].position;
        sample.velocity_raw_s[jam_ch]=(float)filters[jam_ch].velocity;
        const uint16_t stalled=ainekio_p4_feedback_stalled(&progress,mapping,targets);
        if(stalled) {
            assert(stalled==(1U<<3) && !stall_seen);
            stall_seen=true;
        }
        const uint16_t tripped=ainekio_p4_feedback_thermal_step(&thermal,mapping,targets,true,(uint64_t)sim_us);
        if(tripped) {
            assert(tripped==(1U<<3));
            trip_step=step;
            break;
        }
    }
    assert(stall_seen);
    const double trip_seconds=trip_step*0.02;
    assert(trip_seconds>=8.0 && trip_seconds<=10.0);
    printf("In-range jam (610 us vs 500 us inside [500, 2800] us) tripped thermal cutoff in %.2f s.\n",trip_seconds);

    puts("Feedback arrival: endpoint noise within saved tolerance, mapping, freshness, actual target errors, jam timing and signal faults passed.");
}
