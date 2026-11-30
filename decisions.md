# Part 1 — The Visit

> The technician has one hour at one station next week. Which station, what exactly do they do, and what do they check first? Why that station and not the second-best one?

## Station Selection: Station 6

From the study of data and my understanding, the technician should visit Station 6.

The main reason would be immediate rectification of error due to new battery installation since the older battery runs out flat and the battery is replaced and the logger reboots due to which clock appears correct on the local display.

Detection system identifies an approximately **six-hour timestamp offset**.

Incorrect timestamping potentially affects all seven weather parameters with 99% confidence, which is not suitable.

This offset affects **2,661 weather observations** of that session, which is essentially **44% of the recorded dataset** and is leading to duplicate timestamp groups too.

## What Needs to Be Done

The technician should first compare the live logger clock against GPS time and a trusted UTC reference. They should then inspect timezone configuration, GPS synchronization, RTC battery condition and power stability. Once the cause is verified, the necessary corrective action should be performed, followed by validation of newly recorded observations for a duration of time there within it.

A possible range of identification they can follow can be as follows:

1. Compare logger time, GPS time and trusted UTC. Confirm whether the six-hour offset still exists. Preserve current configuration and logs.
2. Check UTC versus local time, timezone settings, daylight-saving configuration and automatic GPS synchronization.
3. Inspect GPS connectivity, real-time clock battery, power stability and previous restart or reset logs.
4. If a configuration or synchronization fault is verified, correct it and ensure that the logger records in UTC. Avoid modifying historical measurements directly.
5. Observe the next available 10-minute logging cycles. Verify correct timestamps, chronological ordering and successful sensor recording.
6. Record the discovered cause, configuration changes, verification results and recommendations for historical timestamp recovery.

## Equipment the Technician Should Carry

A laptop with logger configuration software, appropriate connection cables, a trusted UTC reference, a multimeter, compatible spare RTC battery and a means of backing up logger data.

---

# Part 2 — Your Least Certain Call

> Pick the decision in flags.csv you are least sure about. What is the evidence each way, and what single piece of information would settle it?

The least defensible weather-sensor fault in `flags.csv` is the **S01 atmospheric pressure anomaly (ANOM-000189)**, recorded on March 14, 2025, between 11:00 and 11:50 UTC.

Evidence against a sensor fault includes simultaneous low-pressure anomalies at S02 and S03, whose anomaly intervals overlap with S01. This suggests that the readings may reflect a genuine regional atmospheric pressure event rather than an independent sensor malfunction. The maintenance logs also provide no direct evidence of a pressure sensor fault at S01.

---

# Part 3 — Where the AI Was Wrong

> Give one or two moments where an AI tool gave you something plausible but wrong (code, an explanation, a threshold). Quote it briefly and say how you noticed.

The AI was a companion along the complete project but only helpful if evaluated and cross-referenced correctly.

The workflow establishment started with a base idea provided by me to carry out study of the data presented in the dataset.

Apart from this, the main confusions created by AI were when 2 or more components would be integrated together that would lead to separate establishments of the code and carrying out process in a repeated style.

## For a Prime Example

### During the `flags.csv` and Report Making Process

The baseline that was earlier established was to create separate CSV against the dataset to have a wider grasp of anomalies and then consolidating it in one common source of truth in the `flags.csv` that would be used for the report generation as well.

When working with the AI, it went in the course of refinding anomalies and creating of another pipeline that would recalculate metrics and recompute data that would prove to be waste of time.

---

# Part 4 — Next Year

> The same checker has to run unattended on 500 stations, and nobody will read every flag. What do you change, what do you drop, and what would you refuse to automate?

Currently I have build a pipeline that takes in 8 station data and computes and presents the data for the human to see and make a decision.

But considering the scaling to 500 stations, here the system design would change significantly that moves towards handling station data of a duration of time in a very independent and confident way.

I would work towards:

1. Automating deterministic decisions (metrics, logs, common ground truths).
2. Reduce amount of information that requires human for confirmation.
3. Preserve uncertainty instead of forcing decisions without sufficient evidence.

## Main Changes

### 1. Changing from Historical Data Processing to Incremental Processing

For 500 stations there would be **72,000 recordings/day** (considering 10 mins time interval).

Instead of processing the entire dataset repeatedly, I would process newly received observations and maintain sufficient historical context for each detector.

### 2. Transition from Flag-Based Reporting to Incident-Based Reporting

When scaling the system from 8 to 500 stations, individually monitoring every detected anomaly becomes impractical. The current system generates 251 flags for eight stations, which could translate to approximately 15,700 flags at a similar anomaly rate across 500 stations. To address this, I would transition from flag-based reporting to incident-based reporting, where related anomalies are grouped based on their potential common root cause, temporal overlap, and operational impact.

### 3. Real-Time Monitoring

Currently, the system works on datasets collected previously, validating the observations and detecting anomalies. For 500 stations working unattended, I would opt for shifting towards the real-time monitoring system, which would validate the observations in real time.

Instead of doing batch processing of the entire history of the dataset, there will be incremental processing along with rolling history of the dataset for detecting persistent anomalies, flatlines, gradual drift and calibration change. Each individual station will have its own state, which will allow the system to tell whether an anomaly is temporary or persistent. The related anomalies would be consolidated into incidents with changing severity and evidence depending upon the new observation.

This would ensure that any failure of the equipment, communication interruption and degradation of the sensors is detected early enough so that it does not impact the quality of observations significantly. Critical incidents will lead to instant notification, whereas insignificant or uncertain ones will continue to be monitored.

---

# Part 5 — By Hand

> Without code or AI, work out roughly at what UTC time the sun is highest at station S04 on 20 March 2025. Show your working in a few lines and say what it is useful for here.

Station 04 Details :
Parameter	                                                Actual value
Station:                                        S04 – Foothills Community Garden
Latitude:                                                           39.754° N
Longitude:                                                       105.146° W
Elevation	                                                            1,763 m
Date	                                                        20 March 2025  
  
The Earth rotates ~ 360° in 24 hours 
                    so 360/24= 15°/hour  
  
Which means that each degree of longitude is approx 4 minutes
so 105.146 x 4 = 420.584 minutes = 7 hours 35 seconds  
  
Since S04 lies in Greenwitch : 12:00:00 + 7:00:35 = 19:00:35 UTC  
  
Accounting for the approximate equation of time correction of 7.5 minutes on March 20:
                                                                               19:00:35+00:07:30 = ~19:08 UTC
  
Final Approximation : The Sun reaches its highest position in the sky at approximately 19:08 UTC on 20 March 2025, at station S04. A rough longitude-only calculation gives 19:00 UTC.  
  


