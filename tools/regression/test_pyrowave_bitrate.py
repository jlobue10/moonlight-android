#!/usr/bin/env python3
"""Compile the production PyroWaveBitrate class and check the bitrate a PyroWave stream asks for.

The class holds two things copied from elsewhere, and both are checked against their source:

- the rows of the codec author's bitrate regression (viewing distance of twice the screen
  height), against pyrowave_regression_results.h in the vendored codec tree, evaluated here
  independently of the class;
- the host's rules for what it takes out of a total bitrate (audio, packet headers, parity),
  against values computed from the host client's own headers (Nonary/moonlight-qt at 0feb43f:
  pyrowavebitrate.h, pyrowavebandwidth.h, pyrowavecalibrationpolicy.h, compiled as they are).
  REFERENCE below is that program's output. When Vibepollo changes src/pyrowave_bandwidth.h,
  the class and these values change together.

It also checks the settings path by source: the preference key, its default and its range.
"""
import pathlib, re, subprocess, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parents[2]
JAVA = 'app/src/main/java/com/limelight/nvstream/PyroWaveBitrate.java'
HEADER = 'app/src/main/jni/pyrowave-renderer/pyrowave/eval-results/pyrowave_regression_results.h'

# width height fps chroma444 hdr packetSize criticalFecPercent minParityShards
#   -> recommended picture kbps, total kbps to ask for, picture kbps the host then leaves
# Q width height fps chroma444 hdr dB -> picture kbps at that quality, dB reached by 80 % of it
REFERENCE = '''
1280 720 60 0 0 1392 20 2 140000 195000 143854
1280 720 60 0 0 1024 20 2 140000 190000 141004
1280 720 60 0 0 1392 0 2 140000 160000 140628
1280 720 60 0 0 1392 50 4 140000 225000 143316
1280 720 60 0 0 1392 255 2 140000 295000 141995
1280 720 60 0 0 1200 10 0 140000 180000 142640
1280 720 120 0 0 1392 20 2 275000 375000 277386
1280 720 120 0 0 1024 20 2 275000 370000 276387
1280 720 120 0 0 1392 0 2 275000 315000 279966
1280 720 120 0 0 1392 50 4 275000 435000 276065
1280 720 120 0 0 1392 255 2 275000 580000 278707
1280 720 120 0 0 1200 10 0 275000 345000 275051
1280 800 90 0 0 1392 20 2 220000 300000 223891
1280 800 90 0 0 1024 20 2 220000 295000 222048
1280 800 90 0 0 1392 0 2 220000 250000 221587
1280 800 90 0 0 1392 50 4 220000 345000 222900
1280 800 90 0 0 1392 255 2 220000 450000 221909
1280 800 90 0 0 1200 10 0 220000 280000 223937
1920 1080 60 0 0 1392 20 2 225000 285000 225139
1920 1080 60 0 0 1024 20 2 225000 290000 227673
1920 1080 60 0 0 1392 0 2 225000 255000 225784
1920 1080 60 0 0 1392 50 4 225000 320000 228518
1920 1080 60 0 0 1392 255 2 225000 390000 227857
1920 1080 60 0 0 1200 10 0 225000 275000 226705
1920 1080 120 0 0 1392 20 2 445000 565000 448988
1920 1080 120 0 0 1024 20 2 445000 565000 445977
1920 1080 120 0 0 1392 0 2 445000 500000 446407
1920 1080 120 0 0 1392 50 4 445000 625000 447790
1920 1080 120 0 0 1392 255 2 445000 765000 445148
1920 1080 120 0 0 1200 10 0 445000 540000 447820
1920 1080 60 1 0 1392 20 2 270000 335000 270128
1920 1080 60 1 0 1024 20 2 270000 340000 271242
1920 1080 60 1 0 1392 0 2 270000 305000 270942
1920 1080 60 1 0 1392 50 4 270000 370000 274091
1920 1080 60 1 0 1392 255 2 270000 440000 272770
1920 1080 60 1 0 1200 10 0 270000 325000 270942
1920 1080 60 0 1 1392 20 2 265000 330000 265505
1920 1080 60 0 1 1024 20 2 265000 335000 267025
1920 1080 60 0 1 1392 0 2 265000 300000 266426
1920 1080 60 0 1 1392 50 4 265000 365000 269468
1920 1080 60 0 1 1392 255 2 265000 435000 268147
1920 1080 60 0 1 1200 10 0 265000 320000 266519
1920 1200 60 0 0 1392 20 2 235000 300000 238425
1920 1200 60 0 0 1024 20 2 235000 300000 236574
1920 1200 60 0 0 1392 0 2 235000 270000 239331
1920 1200 60 0 0 1392 50 4 235000 330000 237765
1920 1200 60 0 0 1392 255 2 235000 400000 237104
1920 1200 60 0 0 1200 10 0 235000 285000 235553
2560 1440 60 0 0 1392 20 2 290000 360000 292584
2560 1440 60 0 0 1024 20 2 290000 365000 292792
2560 1440 60 0 0 1392 0 2 290000 330000 293521
2560 1440 60 0 0 1392 50 4 290000 390000 291924
2560 1440 60 0 0 1392 255 2 290000 460000 291264
2560 1440 60 0 0 1200 10 0 290000 350000 293061
2560 1440 120 0 0 1392 20 2 580000 715000 583848
2560 1440 120 0 0 1024 20 2 580000 725000 584647
2560 1440 120 0 0 1392 0 2 580000 650000 580592
2560 1440 120 0 0 1392 50 4 580000 775000 582528
2560 1440 120 0 0 1392 255 2 580000 915000 581207
2560 1440 120 0 0 1200 10 0 580000 690000 580592
2560 1600 120 0 0 1392 20 2 590000 725000 593095
2560 1600 120 0 0 1024 20 2 590000 735000 593080
2560 1600 120 0 0 1392 0 2 590000 665000 594785
2560 1600 120 0 0 1392 50 4 590000 785000 591774
2560 1600 120 0 0 1392 255 2 590000 930000 594416
2560 1600 120 0 0 1200 10 0 590000 705000 593863
2560 1600 120 1 1 1392 20 2 835000 995000 836060
2560 1600 120 1 1 1024 20 2 835000 1015000 835752
2560 1600 120 1 1 1392 0 2 835000 935000 837350
2560 1600 120 1 1 1392 50 4 835000 1060000 839930
2560 1600 120 1 1 1392 255 2 835000 1200000 837473
2560 1600 120 1 1 1200 10 0 835000 980000 837166
3840 2160 60 0 0 1392 20 2 295000 365000 296747
3840 2160 60 0 0 1024 20 2 295000 370000 297008
3840 2160 60 0 0 1392 0 2 295000 335000 298037
3840 2160 60 0 0 1392 50 4 295000 395000 296547
3840 2160 60 0 0 1392 255 2 295000 465000 295226
3840 2160 60 0 0 1200 10 0 295000 355000 297484
3840 2160 116 1 1 1392 20 2 730000 880000 734218
3840 2160 116 1 1 1024 20 2 730000 895000 733624
3840 2160 116 1 1 1392 0 2 730000 820000 733357
3840 2160 116 1 1 1392 50 4 730000 935000 730387
3840 2160 116 1 1 1392 255 2 730000 1075000 732941
3840 2160 116 1 1 1200 10 0 730000 860000 731219
3840 2160 120 1 1 1392 20 2 755000 910000 758645
3840 2160 120 1 1 1024 20 2 755000 925000 757985
3840 2160 120 1 1 1392 0 2 755000 845000 756065
3840 2160 120 1 1 1392 50 4 755000 970000 758215
3840 2160 120 1 1 1392 255 2 755000 1110000 756894
3840 2160 120 1 1 1200 10 0 755000 890000 757539
3840 2160 60 1 1 1392 20 2 380000 460000 382548
3840 2160 60 1 1 1024 20 2 380000 470000 383677
3840 2160 60 1 1 1392 0 2 380000 430000 383193
3840 2160 60 1 1 1392 50 4 380000 490000 382410
3840 2160 60 1 1 1392 255 2 380000 560000 381089
3840 2160 60 1 1 1200 10 0 380000 450000 381534
3552 3840 90 0 0 1392 20 2 440000 540000 440282
3552 3840 90 0 0 1024 20 2 440000 550000 443404
3552 3840 90 0 0 1392 0 2 440000 495000 441250
3552 3840 90 0 0 1392 50 4 440000 590000 443831
3552 3840 90 0 0 1392 255 2 440000 695000 442840
3552 3840 90 0 0 1200 10 0 440000 525000 441250
854 480 60 0 0 1392 20 2 140000 195000 143854
854 480 60 0 0 1024 20 2 140000 190000 141004
854 480 60 0 0 1392 0 2 140000 160000 140628
854 480 60 0 0 1392 50 4 140000 225000 143316
854 480 60 0 0 1392 255 2 140000 295000 141995
854 480 60 0 0 1200 10 0 140000 180000 142640
7680 4320 60 0 0 1392 20 2 295000 365000 296747
7680 4320 60 0 0 1024 20 2 295000 370000 297008
7680 4320 60 0 0 1392 0 2 295000 335000 298037
7680 4320 60 0 0 1392 50 4 295000 395000 296547
7680 4320 60 0 0 1392 255 2 295000 465000 295226
7680 4320 60 0 0 1200 10 0 295000 355000 297484
1920 1080 30 0 0 1392 20 2 115000 150000 117561
1920 1080 30 0 0 1024 20 2 115000 150000 116647
1920 1080 30 0 0 1392 0 2 115000 135000 118053
1920 1080 30 0 0 1392 50 4 115000 165000 117231
1920 1080 30 0 0 1392 255 2 115000 200000 116901
1920 1080 30 0 0 1200 10 0 115000 145000 118329
1920 1080 240 0 0 1392 20 2 885000 1115000 887654
1920 1080 240 0 0 1024 20 2 885000 1120000 886333
1920 1080 240 0 0 1392 0 2 885000 990000 885073
1920 1080 240 0 0 1392 50 4 885000 1235000 885012
1920 1080 240 0 0 1392 255 2 885000 1520000 885012
1920 1080 240 0 0 1200 10 0 885000 1070000 889128
Q 1280 720 60 0 0 30.00 88917.821 27.8113
Q 1280 720 60 0 0 32.50 110862.448 29.9720
Q 1280 720 60 0 0 35.00 135423.144 32.2053
Q 1280 720 60 0 0 37.25 161562.961 34.4216
Q 1280 720 60 0 0 42.00 236969.543 39.4292
Q 1280 720 60 0 0 50.00 351109.017 44.4365
Q 1280 720 120 0 0 30.00 177835.642 27.8113
Q 1280 720 120 0 0 32.50 221724.897 29.9720
Q 1280 720 120 0 0 35.00 270846.289 32.2053
Q 1280 720 120 0 0 37.25 323125.921 34.4216
Q 1280 720 120 0 0 42.00 473939.087 39.4292
Q 1280 720 120 0 0 50.00 702218.035 44.4365
Q 1280 800 90 0 0 30.00 143548.646 27.8696
Q 1280 800 90 0 0 32.50 180514.093 30.0640
Q 1280 800 90 0 0 35.00 218252.477 32.1260
Q 1280 800 90 0 0 37.25 257421.791 34.1862
Q 1280 800 90 0 0 42.00 367162.629 39.1145
Q 1280 800 90 0 0 50.00 563075.046 44.7591
Q 1920 1080 60 0 0 30.00 132290.522 28.6853
Q 1920 1080 60 0 0 32.50 178050.311 30.5043
Q 1920 1080 60 0 0 35.00 220301.260 32.3892
Q 1920 1080 60 0 0 37.25 258975.093 34.2376
Q 1920 1080 60 0 0 42.00 347838.613 38.3450
Q 1920 1080 60 0 0 50.00 543266.028 46.0731
Q 1920 1080 120 0 0 30.00 264581.044 28.6853
Q 1920 1080 120 0 0 32.50 356100.622 30.5043
Q 1920 1080 120 0 0 35.00 440602.520 32.3892
Q 1920 1080 120 0 0 37.25 517950.186 34.2376
Q 1920 1080 120 0 0 42.00 695677.227 38.3450
Q 1920 1080 120 0 0 50.00 1086532.055 46.0731
Q 1920 1080 60 1 0 30.00 150999.823 28.8732
Q 1920 1080 60 1 0 32.50 210587.956 30.6518
Q 1920 1080 60 1 0 35.00 266745.000 32.6353
Q 1920 1080 60 1 0 37.25 317408.700 34.4358
Q 1920 1080 60 1 0 42.00 421277.421 38.2139
Q 1920 1080 60 1 0 50.00 649943.305 45.8126
Q 1920 1080 60 0 1 30.00 158748.627 28.6853
Q 1920 1080 60 0 1 32.50 213660.373 30.5043
Q 1920 1080 60 0 1 35.00 264361.512 32.3892
Q 1920 1080 60 0 1 37.25 310770.111 34.2376
Q 1920 1080 60 0 1 42.00 417406.336 38.3450
Q 1920 1080 60 0 1 50.00 651919.233 46.0731
Q 1920 1200 60 0 0 30.00 136965.682 28.7702
Q 1920 1200 60 0 0 32.50 188861.013 30.6341
Q 1920 1200 60 0 0 35.00 234516.263 32.4329
Q 1920 1200 60 0 0 37.25 276177.253 34.2531
Q 1920 1200 60 0 0 42.00 371574.064 38.3504
Q 1920 1200 60 0 0 50.00 573518.688 45.9160
Q 2560 1440 60 0 0 30.00 148045.870 28.8114
Q 2560 1440 60 0 0 32.50 215672.951 30.9832
Q 2560 1440 60 0 0 35.00 289232.211 33.0279
Q 2560 1440 60 0 0 37.25 350558.758 34.6929
Q 2560 1440 60 0 0 42.00 483225.014 38.5548
Q 2560 1440 60 0 0 50.00 737924.518 45.4112
Q 2560 1440 120 0 0 30.00 296091.740 28.8114
Q 2560 1440 120 0 0 32.50 431345.902 30.9832
Q 2560 1440 120 0 0 35.00 578464.422 33.0279
Q 2560 1440 120 0 0 37.25 701117.516 34.6929
Q 2560 1440 120 0 0 42.00 966450.028 38.5548
Q 2560 1440 120 0 0 50.00 1475849.037 45.4112
Q 2560 1600 120 0 0 30.00 297068.629 28.7608
Q 2560 1600 120 0 0 32.50 430033.919 30.9794
Q 2560 1600 120 0 0 35.00 589309.923 33.1685
Q 2560 1600 120 0 0 37.25 725513.712 34.8605
Q 2560 1600 120 0 0 42.00 1012876.064 38.6646
Q 2560 1600 120 0 0 50.00 1564100.378 45.5490
Q 2560 1600 120 1 1 30.00 380587.048 28.8781
Q 2560 1600 120 1 1 32.50 577849.872 31.1704
Q 2560 1600 120 1 1 35.00 830133.985 33.3667
Q 2560 1600 120 1 1 37.25 1044035.213 35.0536
Q 2560 1600 120 1 1 42.00 1505666.099 38.8456
Q 2560 1600 120 1 1 50.00 2324472.349 45.6864
Q 3840 2160 60 0 0 30.00 166197.698 28.3909
Q 3840 2160 60 0 0 32.50 221839.167 30.5457
Q 3840 2160 60 0 0 35.00 291016.998 32.9519
Q 3840 2160 60 0 0 37.25 368636.302 35.1223
Q 3840 2160 60 0 0 42.00 604459.308 39.7897
Q 3840 2160 60 0 0 50.00 1094426.626 46.7381
Q 3840 2160 116 1 1 30.00 397191.453 28.5303
Q 3840 2160 116 1 1 32.50 542489.712 30.6809
Q 3840 2160 116 1 1 35.00 728023.422 33.1136
Q 3840 2160 116 1 1 37.25 946439.007 35.3326
Q 3840 2160 116 1 1 42.00 1658577.976 40.0028
Q 3840 2160 116 1 1 50.00 3104685.540 46.6506
Q 3840 2160 120 1 1 30.00 410887.710 28.5303
Q 3840 2160 120 1 1 32.50 561196.254 30.6809
Q 3840 2160 120 1 1 35.00 753127.678 33.1136
Q 3840 2160 120 1 1 37.25 979074.834 35.3326
Q 3840 2160 120 1 1 42.00 1715770.320 40.0028
Q 3840 2160 120 1 1 50.00 3211743.663 46.6506
Q 3840 2160 60 1 1 30.00 205443.855 28.5303
Q 3840 2160 60 1 1 32.50 280598.127 30.6809
Q 3840 2160 60 1 1 35.00 376563.839 33.1136
Q 3840 2160 60 1 1 37.25 489537.417 35.3326
Q 3840 2160 60 1 1 42.00 857885.160 40.0028
Q 3840 2160 60 1 1 50.00 1605871.831 46.6506
Q 3552 3840 90 0 0 30.00 249296.547 28.3909
Q 3552 3840 90 0 0 32.50 332758.751 30.5457
Q 3552 3840 90 0 0 35.00 436525.497 32.9519
Q 3552 3840 90 0 0 37.25 552954.452 35.1223
Q 3552 3840 90 0 0 42.00 906688.962 39.7897
Q 3552 3840 90 0 0 50.00 1641639.939 46.7381
Q 854 480 60 0 0 30.00 88917.821 27.8113
Q 854 480 60 0 0 32.50 110862.448 29.9720
Q 854 480 60 0 0 35.00 135423.144 32.2053
Q 854 480 60 0 0 37.25 161562.961 34.4216
Q 854 480 60 0 0 42.00 236969.543 39.4292
Q 854 480 60 0 0 50.00 351109.017 44.4365
Q 7680 4320 60 0 0 30.00 166197.698 28.3909
Q 7680 4320 60 0 0 32.50 221839.167 30.5457
Q 7680 4320 60 0 0 35.00 291016.998 32.9519
Q 7680 4320 60 0 0 37.25 368636.302 35.1223
Q 7680 4320 60 0 0 42.00 604459.308 39.7897
Q 7680 4320 60 0 0 50.00 1094426.626 46.7381
Q 1920 1080 30 0 0 30.00 66145.261 28.6853
Q 1920 1080 30 0 0 32.50 89025.155 30.5043
Q 1920 1080 30 0 0 35.00 110150.630 32.3892
Q 1920 1080 30 0 0 37.25 129487.546 34.2376
Q 1920 1080 30 0 0 42.00 173919.307 38.3450
Q 1920 1080 30 0 0 50.00 271633.014 46.0731
Q 1920 1080 240 0 0 30.00 529162.088 28.6853
Q 1920 1080 240 0 0 32.50 712201.243 30.5043
Q 1920 1080 240 0 0 35.00 881205.040 32.3892
Q 1920 1080 240 0 0 37.25 1035900.371 34.2376
Q 1920 1080 240 0 0 42.00 1391354.454 38.3450
Q 1920 1080 240 0 0 50.00 2173064.110 46.0731
'''

source = (ROOT / JAVA).read_text(encoding='utf-8')
source = re.sub(r'^package [^\n]*\n', '', source, flags=re.M)

rows = []
for m in re.finditer(r'\{ (\d+), (\d+), ([01]), \{ ([^}]*) \} \}', (ROOT / HEADER).read_text(encoding='utf-8')):
    if int(m.group(2)) == 8:    # PYROWAVE_HEIGHT_FACTOR_2_00
        rows.append('%s %s %s' % (m.group(1), m.group(3), ' '.join(c.strip() for c in m.group(4).split(','))))
assert len(rows) == 42, len(rows)

failures = []


def source_check(ok, name):
    print(('PASS ' if ok else 'FAIL ') + name)
    if not ok:
        failures.append(name)


prefs_xml = (ROOT / 'app/src/main/res/xml/preferences.xml').read_text(encoding='utf-8')
block = re.search(r'<com\.limelight\.preferences\.SeekBarPreference(?:(?!/>).)*?android:key="seekbar_pyrowave_quality_percent"(?:(?!/>).)*?/>',
                  prefs_xml, flags=re.S)
source_check(block is not None, 'the settings screen has the quality slider')
if block is not None:
    text = block.group(0)
    source_check('android:defaultValue="100"' in text and 'seekbar:min="25"' in text and 'android:max="400"' in text,
                 'the slider defaults to 100 and runs from 25 to 400')
prefs_java = (ROOT / 'app/src/main/java/com/limelight/preferences/PreferenceConfiguration.java').read_text(encoding='utf-8')
source_check(re.search(r'PYROWAVE_QUALITY_PERCENT_PREF_STRING = "seekbar_pyrowave_quality_percent"', prefs_java) is not None
             and re.search(r'prefs\.getInt\(PYROWAVE_QUALITY_PERCENT_PREF_STRING, 100\)', prefs_java) is not None,
             'the preference is read under the same key with the same default')
source_check('seekbar_pyrowave_bpp_x100' not in prefs_xml and 'pyroWaveBpp' not in prefs_java,
             'the bits-per-pixel setting is gone')
connection = (ROOT / 'app/src/main/java/com/limelight/nvstream/NvConnection.java').read_text(encoding='utf-8')
source_check('PyroWaveBitrate.requestKbps(' in connection and 'getPyroWaveQualityPercent()' in connection
             and 'context.pyroWaveCriticalFecPercent' in connection and 'getPyroWaveMaxMbps()' in connection,
             'the connection asks PyroWaveBitrate for the total, with the host\'s parity share and the cap')
source_check(re.search(r'getOptionalByte\(serverInfo, "PyroWaveCriticalFecPercentage"\)', connection) is not None
             and re.search(r'getOptionalByte\(serverInfo, "PyroWaveMinParityShards"\)', connection) is not None,
             'the host\'s parity settings are read from its server information')

support = r'''
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.List;

public class PyroBitrateRegression {
    static int checks, failures;
    static void check(boolean ok, String name) { checks++; System.out.println((ok ? "PASS " : "FAIL ") + name); if (!ok) failures++; }
    static boolean near(double a, double b, double tolerance) { return Math.abs(a - b) <= tolerance; }

    public static void main(String[] args) throws Exception {
        // The table and its evaluation against the vendored header, evaluated here on its own.
        int[][] sizes = {{1280, 720}, {1600, 900}, {1920, 1080}, {2560, 1440}, {3200, 1800}, {3840, 2160}};
        int rowCount = 0, rowMismatches = 0;
        String firstRow = "";
        for (String line : Files.readAllLines(Paths.get(args[0]))) {
            String[] f = line.trim().split(" ");
            int db = Integer.parseInt(f[0]);
            boolean chroma444 = f[1].equals("1");
            for (int[] size : sizes) {
                double x = Math.sqrt((double) size[0] * size[1] * 1e-6) - 2.0, power = 1.0, estimate = 0.0;
                for (int i = 0; i < 8; i++) { estimate += power * Double.parseDouble(f[2 + i]); power *= x; }
                double expected = estimate * 8e-3 * 60;
                double got = PyroWaveBitrate.regressionMbits(size[0], size[1], 60, chroma444, db);
                rowCount++;
                if (!near(got, expected, 1e-9 * Math.abs(expected))) {
                    if (rowMismatches++ == 0) firstRow = line + " at " + size[0] + "x" + size[1] + ": " + got + " != " + expected;
                }
            }
        }
        check(rowCount == 42 * sizes.length && rowMismatches == 0,
                "the class holds the author's regression as the vendored codec tree has it (" + rowCount + " values" + (rowMismatches == 0 ? "" : ", first difference: " + firstRow) + ")");

        // The host client's own headers.
        int cases = 0, imageWrong = 0, totalWrong = 0, leftWrong = 0, qualityCases = 0, qualityWrong = 0, inverseWrong = 0;
        String first = "";
        List<String> reference = Files.readAllLines(Paths.get(args[1]));
        for (String line : reference) {
            String[] f = line.trim().split(" ");
            if (f.length < 2) continue;
            if (f[0].equals("Q")) {
                int w = Integer.parseInt(f[1]), h = Integer.parseInt(f[2]), fps = Integer.parseInt(f[3]);
                boolean c444 = f[4].equals("1"), hdr = f[5].equals("1");
                double db = Double.parseDouble(f[6]), kbps = Double.parseDouble(f[7]), inverse = Double.parseDouble(f[8]);
                qualityCases++;
                if (!near(PyroWaveBitrate.imageKbpsForQuality(w, h, fps, c444, hdr, db), kbps, 0.01)) qualityWrong++;
                if (!near(PyroWaveBitrate.qualityDb(w, h, fps, c444, hdr, kbps * 0.8), inverse, 1e-3)) inverseWrong++;
                continue;
            }
            int w = Integer.parseInt(f[0]), h = Integer.parseInt(f[1]), fps = Integer.parseInt(f[2]);
            boolean c444 = f[3].equals("1"), hdr = f[4].equals("1");
            int packet = Integer.parseInt(f[5]), fec = Integer.parseInt(f[6]), parity = Integer.parseInt(f[7]);
            int image = Integer.parseInt(f[8]), total = Integer.parseInt(f[9]), left = Integer.parseInt(f[10]);
            cases++;
            int gotImage = PyroWaveBitrate.imageKbps(w, h, fps, c444, hdr, 100);
            int gotTotal = PyroWaveBitrate.totalKbps(image, fps, packet, fec, parity);
            int gotLeft = PyroWaveBitrate.imageKbpsOfTotal(total, fps, packet, fec, parity);
            if (gotImage != image) imageWrong++;
            if (gotTotal != total) totalWrong++;
            if (gotLeft != left) leftWrong++;
            if ((gotImage != image || gotTotal != total || gotLeft != left) && first.isEmpty()) {
                first = line + " -> " + gotImage + " " + gotTotal + " " + gotLeft;
            }
        }
        check(cases == 126 && imageWrong == 0, "the recommended picture bitrate matches the host client's in " + cases + " cases" + (imageWrong == 0 ? "" : " (" + imageWrong + " differ, first: " + first + ")"));
        check(totalWrong == 0, "the total to ask for matches the host client's, for six packet and parity settings" + (totalWrong == 0 ? "" : " (" + totalWrong + " differ, first: " + first + ")"));
        check(leftWrong == 0, "what the host leaves for the picture matches as well" + (leftWrong == 0 ? "" : " (" + leftWrong + " differ, first: " + first + ")"));
        check(qualityCases == 126 && qualityWrong == 0, "the picture bitrate for a quality level matches between the whole-dB levels too");
        check(inverseWrong == 0, "the quality a bitrate reaches matches, below the table as well");

        // The figures Vibepollo's docs/pyrowave-protocol.md gives for its own client's default.
        check(PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 0, 1392, 20, 2) == 285_000, "1080p60 asks for 285 Mbps (was 199)");
        check(PyroWaveBitrate.requestKbps(2560, 1440, 60, false, false, 100, 0, 1392, 20, 2) == 360_000, "1440p60 asks for 360 Mbps (was 354)");
        check(PyroWaveBitrate.requestKbps(3840, 2160, 60, false, false, 100, 0, 1392, 20, 2) == 365_000, "4K60 asks for 365 Mbps (was 796)");
        check(PyroWaveBitrate.requestKbps(1280, 720, 60, false, false, 100, 0, 1392, 20, 2) == 195_000, "720p60 asks for 195 Mbps (was 88)");
        check(PyroWaveBitrate.totalKbps(PyroWaveBitrate.imageKbps(3840, 2160, 120, true, true, 100), 120, 1392, 20, 2) == 910_000
                        && PyroWaveBitrate.requestKbps(3840, 2160, 120, true, true, 100, 0, 1392, 20, 2) == PyroWaveBitrate.MAX_TOTAL_KBPS,
                "4K120 4:4:4 HDR10 would need 910 Mbps and is held at what a host accepts");

        // What the flat 1.6 bits per pixel of 20.6.4 and earlier left for the picture.
        int old720 = (int) (1280.0 * 720 * 60 * 1.6 / 1000), old1080 = (int) (1920.0 * 1080 * 60 * 1.6 / 1000);
        int left720 = PyroWaveBitrate.imageKbpsOfTotal(old720, 60, 1392, 20, 2);
        int left1080 = PyroWaveBitrate.imageKbpsOfTotal(old1080, 60, 1392, 20, 2);
        check(left720 < 70_000 && PyroWaveBitrate.imageKbps(1280, 720, 60, false, false, 100) == 140_000
                        && left1080 < 150_000 && PyroWaveBitrate.imageKbps(1920, 1080, 60, false, false, 100) == 225_000,
                "the old default left the picture " + left720 / 1000 + " of 140 Mbps at 720p60 and " + left1080 / 1000 + " of 225 at 1080p60");
        check(PyroWaveBitrate.qualityDb(1280, 720, 60, false, false, left720) < 28.0
                        && PyroWaveBitrate.qualityDb(1920, 1080, 60, false, false, left1080) < 31.5,
                "which is below 28 dB and below 31.5 dB on the author's scale, against a target of 35");

        // The total always leaves the picture what was asked, and not a step more than needed.
        int[][] modes = {{1280, 720, 60}, {1280, 800, 90}, {1920, 1080, 60}, {1920, 1080, 120}, {2560, 1440, 60},
                {2560, 1600, 120}, {3840, 2160, 60}, {3552, 3840, 90}, {1920, 1080, 30}, {1920, 1080, 240}};
        int[][] nets = {{1392, 20, 2}, {1024, 20, 2}, {1392, 0, 2}, {1392, 50, 4}, {1392, 255, 2}, {1200, 10, 0}, {1392, -1, -1}};
        int swept = 0, short_ = 0, loose = 0, notMonotonic = 0, belowTarget = 0;
        for (int[] m : modes) for (int c = 0; c < 4; c++) {
            boolean c444 = (c & 1) != 0, hdr = (c & 2) != 0;
            int previous = 0;
            for (int percent = 25; percent <= 400; percent += 25) {
                int image = PyroWaveBitrate.imageKbps(m[0], m[1], m[2], c444, hdr, percent);
                if (image < previous) notMonotonic++;
                previous = image;
                for (int[] n : nets) {
                    int total = PyroWaveBitrate.totalKbps(image, m[2], n[0], n[1], n[2]);
                    swept++;
                    if (PyroWaveBitrate.imageKbpsOfTotal(total, m[2], n[0], n[1], n[2]) < image) short_++;
                    if (PyroWaveBitrate.imageKbpsOfTotal(total - PyroWaveBitrate.STEP_KBPS, m[2], n[0], n[1], n[2]) >= image) loose++;
                    if (percent == 100 && PyroWaveBitrate.qualityDb(m[0], m[1], m[2], c444, hdr,
                            PyroWaveBitrate.imageKbpsOfTotal(total, m[2], n[0], n[1], n[2])) < 35.0) belowTarget++;
                }
            }
        }
        check(short_ == 0, "the total leaves the picture its bitrate in all " + swept + " combinations of mode, quality and transport");
        check(loose == 0, "and one step less would not (" + loose + " exceptions)");
        check(notMonotonic == 0, "a higher quality setting never asks for less");
        check(belowTarget == 0, "at 100 the picture reaches the author's 35 dB in every mode");

        // The setting, the cap and unknown hosts.
        check(PyroWaveBitrate.imageKbps(1920, 1080, 60, false, false, 50) == 115_000
                        && PyroWaveBitrate.imageKbps(1920, 1080, 60, false, false, 200) == 450_000,
                "50 and 200 are half and twice the recommended picture bitrate, rounded up to 5 Mbps");
        check(PyroWaveBitrate.imageKbps(1920, 1080, 60, false, false, 1) == PyroWaveBitrate.imageKbps(1920, 1080, 60, false, false, 25)
                        && PyroWaveBitrate.imageKbps(1920, 1080, 60, false, false, 5000) == PyroWaveBitrate.imageKbps(1920, 1080, 60, false, false, 400),
                "a setting outside 25 to 400 counts as the nearest end");
        check(PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 150, 1392, 20, 2) == 150_000
                        && PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 2500, 1392, 20, 2) == 285_000,
                "the cap limits the total and does nothing above it");
        check(PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 0, 1392, -1, -1) == 285_000
                        && PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 0, 1392, 300, 999) == 285_000,
                "a host that does not state its parity settings is taken to use Vibepollo's defaults");
        check(PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 0, 1392, 0, 2) < 285_000
                        && PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 0, 1392, 50, 2) > 285_000,
                "a host with less or more parity is asked for less or more");
        check(PyroWaveBitrate.requestKbps(1920, 1080, 60, true, false, 100, 0, 1392, 20, 2) > 285_000
                        && PyroWaveBitrate.requestKbps(1920, 1080, 60, false, true, 100, 0, 1392, 20, 2) > 285_000
                        && PyroWaveBitrate.requestKbps(1920, 1080, 120, false, false, 100, 0, 1392, 20, 2) > 2 * 285_000 - 20_000,
                "4:4:4, HDR10 and a higher frame rate ask for more");
        check(PyroWaveBitrate.requestKbps(640, 360, 60, false, false, 100, 0, 1392, 20, 2) == PyroWaveBitrate.requestKbps(1280, 720, 60, false, false, 100, 0, 1392, 20, 2)
                        && PyroWaveBitrate.requestKbps(7680, 4320, 60, false, false, 100, 0, 1392, 20, 2) == PyroWaveBitrate.requestKbps(3840, 2160, 60, false, false, 100, 0, 1392, 20, 2),
                "sizes outside the regression (720p to 4K) use its nearest end");
        check(PyroWaveBitrate.requestKbps(1920, 1080, 0, false, false, 100, 0, 1392, 20, 2) > 0
                        && PyroWaveBitrate.requestKbps(1920, 1080, 60, false, false, 100, 0, 0, 20, 2) >= 500,
                "a frame rate or packet size of zero does not divide by zero");

        System.out.println(checks + " checks, " + failures + " failures");
        if (failures != 0) System.exit(1);
    }
}
'''
with tempfile.TemporaryDirectory(prefix='pyrowave-bitrate-') as directory:
    work = pathlib.Path(directory)
    (work / 'PyroWaveBitrate.java').write_text(source, encoding='utf-8')
    (work / 'PyroBitrateRegression.java').write_text(support, encoding='utf-8')
    (work / 'rows.txt').write_text('\n'.join(rows) + '\n', encoding='utf-8')
    (work / 'reference.txt').write_text(REFERENCE.strip() + '\n', encoding='utf-8')
    subprocess.run(['java', 'com.sun.tools.javac.Main', '-d', str(work),
                    str(work / 'PyroWaveBitrate.java'), str(work / 'PyroBitrateRegression.java')], check=True)
    code = subprocess.run(['java', '-cp', str(work), 'PyroBitrateRegression',
                           str(work / 'rows.txt'), str(work / 'reference.txt')]).returncode
if failures:
    print('%d source checks failed: %s' % (len(failures), '; '.join(failures)))
raise SystemExit(1 if failures or code != 0 else 0)
