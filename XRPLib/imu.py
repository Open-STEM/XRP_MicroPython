# LSM6DSO 3D accelerometer and 3D gyroscope seneor micropython drive
# ver: 1.0
# License: MIT
# Author: shaoziyang (shaoziyang@micropython.org.cn)
# v1.0 2019.7
try:
    from .imu_defs import *
    from uctypes import struct, addressof
except (TypeError, ModuleNotFoundError):
    LSM_ADDR_PRIMARY = 0x6A
    # Import wrapped in a try/except so that autodoc generation can process properly
    pass
from machine import I2C, Pin, Timer, disable_irq, enable_irq
from .board import Board
import time, math, json
import micropython

class IMU():

    _DEFAULT_IMU_INSTANCE = None

    # Rest detection. The robot counts as at rest once the gyro and the accelerometer
    # have both stayed close to their own low-pass filtered values for REST_MIN_TIME.
    REST_GYRO_THRESHOLD = 500   # mdps, largest gyro deviation from its filtered value
    REST_ACC_THRESHOLD = 30     # mg, largest accelerometer deviation from its filtered value
    REST_MAX_BIAS = 5000        # mdps, a filtered rate above this is a slow turn, not a bias
    REST_MIN_TIME = 1.5         # seconds of quiet before rest is declared
    REST_FILTER_TAU = 0.5       # seconds, time constant of the low-pass filters
    BIAS_FILTER_TAU = 2.0       # seconds, how fast the gyro offsets follow the filtered gyro at rest

    # The gyro reads up to a few hundred dps for about 70 ms after it is reset or its rate
    # is changed. Readings are ignored for this long so that they never reach the angles.
    STARTUP_SETTLE_TIME = 0.2   # seconds

    # Gyro offsets are kept in a file on the board's flash so they survive a power cycle.
    # The file sits next to the library, so it does not clutter the user's own files.
    OFFSET_FILE = "/lib/XRPLib/imu_gyro_offsets.json"
    OFFSET_SAVE_TIME = 5.0      # seconds at rest before the offsets are considered for saving
    OFFSET_SAVE_THRESHOLD = 100 # mdps, only save when an offset has moved this far from the saved one
    OFFSET_SETTLED_THRESHOLD = 30 # mdps, only save once the offsets are this close to the filtered gyro

    @classmethod
    def get_default_imu(cls):
        """
        Get the default XRP IMU instance. This is a singleton, so only one instance of the drivetrain will ever exist.

        The gyro is no longer calibrated here. Its offsets are loaded from the board's flash
        and are corrected automatically whenever the robot is at rest.
        """

        if cls._DEFAULT_IMU_INSTANCE is None:
            cls._DEFAULT_IMU_INSTANCE = cls()
        return cls._DEFAULT_IMU_INSTANCE

    def __init__(self, scl_pin: int|str = "I2C_SCL_1", sda_pin: int|str = "I2C_SDA_1", addr=LSM_ADDR_PRIMARY):
        # Cached once at construction so the hard-IRQ update handler never calls get_type().
        self._is_nanoxrp = Board.get_type() == Board.NANO

        # I2C values
        self.i2c = I2C(id=1, scl=Pin(scl_pin), sda=Pin(sda_pin), freq=400000)
        self.addr = addr

        # Gyro offsets from the last time they were saved, or None if there are none
        self._saved_gyro_offsets = self._load_gyro_offsets()
        self._save_pending = False
        # Bound once here so the timer callback can schedule it without allocating
        self._save_gyro_offsets_ref = self._save_gyro_offsets

        # Initialize member variables
        self._reset_member_variables()

        # Transmit and recieve buffers
        self.tb = bytearray(1)
        self.rb = bytearray(1)

        # Copies of registers. Bytes and structs share the same memory
        # addresses, so changing one changes the other
        self.reg_ctrl1_xl_byte   = bytearray(1)
        self.reg_ctrl2_g_byte    = bytearray(1)
        self.reg_ctrl3_c_byte    = bytearray(1)
        self.reg_ctrl1_xl_bits   = struct(addressof(self.reg_ctrl1_xl_byte), LSM_REG_LAYOUT_CTRL1_XL)
        self.reg_ctrl2_g_bits    = struct(addressof(self.reg_ctrl2_g_byte), LSM_REG_LAYOUT_CTRL2_G)
        self.reg_ctrl3_c_bits    = struct(addressof(self.reg_ctrl3_c_byte), LSM_REG_LAYOUT_CTRL3_C)

        # Create timer
        self.update_timer = Timer(-1)

        # Check if the IMU is connected
        if not self.is_connected():
            # TODO - do somehting intelligent here
            pass
        
        # Reset sensor to clear any previous configuration
        # reset() also sets the board to the default config
        self.reset()
        
    def _default_config(self):
        # Enable block data update
        self._set_bdu()

        # Set default scale for each sensor
        self.acc_scale('16g')
        self.gyro_scale('2000dps')

        # Set default rate for each sensor
        self.acc_rate('208Hz')
        self.gyro_rate('208Hz')

    """
        The following are private helper methods to read and write registers, as well as to convert the read values to the correct unit.
    """

    def _reset_member_variables(self):
        # Vector of IMU measurements
        self.irq_v = [[0, 0, 0], [0, 0, 0]]

        # Sensor offsets. The gyro offsets start from the saved ones, if there are any,
        # and are then corrected whenever the robot is at rest.
        saved = self._saved_gyro_offsets
        self.gyro_offsets = list(saved) if saved else [0,0,0]
        self.acc_offsets = [0,0,0]
        self._gyro_offsets_valid = saved is not None

        # Scale factors when ranges are changed
        self._acc_scale_factor = 1
        self._gyro_scale_factor = 1

        # Angle integrators
        self.running_pitch = 0
        self.running_yaw = 0
        self.running_roll = 0

        # Rest detection state
        self._rest_gyro_lp = [0,0,0]
        self._rest_acc_lp = [0,0,0]
        self._rest_filter_reset = True
        self._rest_count = 0
        self._at_rest = False

    def _reset_rest_detection(self):
        # The filters restart from the next sample and rest has to be earned again
        self._rest_filter_reset = True
        self._rest_count = 0
        self._at_rest = False

    def _load_gyro_offsets(self):
        # Returns the saved gyro offsets in mdps, or None if there is no usable file
        try:
            with open(self.OFFSET_FILE) as f:
                offsets = json.load(f)["gyro_offsets_mdps"]
            if len(offsets) != 3:
                return None
            for value in offsets:
                if not -self.REST_MAX_BIAS < value < self.REST_MAX_BIAS:
                    return None
            return [float(value) for value in offsets]
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _save_gyro_offsets(self, _=None):
        # Runs from the main context through micropython.schedule(), never in the timer callback
        offsets = list(self.gyro_offsets)
        try:
            with open(self.OFFSET_FILE, "w") as f:
                json.dump({"gyro_offsets_mdps": offsets}, f)
            self._saved_gyro_offsets = offsets
        except OSError:
            pass
        self._save_pending = False

    def _int16(self, d):
        return d if d < 0x8000 else d - 0x10000

    def _setreg(self, reg, dat):
        self.tb[0] = dat
        self.i2c.writeto_mem(self.addr, reg, self.tb)

    def _getreg(self, reg):
        self.i2c.readfrom_mem_into(self.addr, reg, self.rb)
        return self.rb[0]

    def _getregs(self, reg, num_bytes):
        rx_buf = bytearray(num_bytes)
        self.i2c.readfrom_mem_into(self.addr, reg, rx_buf)
        return rx_buf

    def _get2reg(self, reg):
        return self._getreg(reg) + self._getreg(reg+1) * 256

    def _r_w_reg(self, reg, dat, mask):
        self._getreg(reg)
        self.rb[0] = (self.rb[0] & mask) | dat
        self._setreg(reg, self.rb[0])

    def _set_bdu(self, bdu = True):
        """
        Sets Block Data Update bit
        """
        self.reg_ctrl3_c_byte[0] = self._getreg(LSM_REG_CTRL3_C)
        self.reg_ctrl3_c_bits.BDU = bdu
        self._setreg(LSM_REG_CTRL3_C, self.reg_ctrl3_c_byte[0])

    def _set_if_inc(self, if_inc = True):
        """
        Sets InterFace INCrement bit
        """
        self.reg_ctrl3_c_byte[0] = self._getreg(LSM_REG_CTRL3_C)
        self.reg_ctrl3_c_bits.IF_INC = if_inc
        self._setreg(LSM_REG_CTRL3_C, self.reg_ctrl3_c_byte[0])

    def _raw_to_mg(self, raw):
        return self._int16((raw[1] << 8) | raw[0]) * LSM_MG_PER_LSB_2G * self._acc_scale_factor

    def _raw_to_mdps(self, raw):
        return self._int16((raw[1] << 8) | raw[0]) * LSM_MDPS_PER_LSB_125DPS * self._gyro_scale_factor
    
    """
        Public facing API Methods
    """

    def is_connected(self):
        """
        Checks whether the IMU is connected

        :return: True if WHO_AM_I value is correct, otherwise False
        :rtype: bool
        """
        who_am_i = self._getreg(LSM_REG_WHO_AM_I)
        return who_am_i == LSM_WHO_AM_I_VALUE

    def reset(self, wait_for_reset = True, wait_timeout_ms = 100):
        """
        Resets the IMU, and restores all registers to their default values

        :param wait_for_reset: Whether to wait for reset to complete
        :type wait_for_reset: bool
        :param wait_timeout_ms: Timeout in milliseconds when waiting for reset
        :type wait_timeout_ms: int
        :return: False if timeout occurred, otherwise True
        :rtype: bool
        """
        # Stop timer
        self._stop_timer()

        # Reset member variables
        self._reset_member_variables()

        # Set BOOT and SW_RESET bits
        self.reg_ctrl3_c_byte[0] = self._getreg(LSM_REG_CTRL3_C)
        self.reg_ctrl3_c_bits.BOOT = 1
        self.reg_ctrl3_c_bits.SW_RESET = 1
        self._setreg(LSM_REG_CTRL3_C, self.reg_ctrl3_c_byte[0])

        # Wait for reset to complete, if requested
        if wait_for_reset:
            # Loop with timeout
            t0 = time.ticks_ms()
            while time.ticks_ms() < (t0 + wait_timeout_ms):
                # Check if register has returned to default value (0x04)
                self.reg_ctrl3_c_byte[0] = self._getreg(LSM_REG_CTRL3_C)
                if self.reg_ctrl3_c_byte[0] == 0x04:
                    self._default_config()
                    self._start_timer()
                    return True
            # Timeout occurred
            # Attempt to set default config anyways
            self._default_config()
            self._start_timer()
            return False
        else:
            self._default_config()
            self._start_timer()
            return True

    def get_acc_x(self):
        """
        :return: The current reading for the accelerometer's X-axis, in mg
        :rtype: int
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTX_L_A, 2)

        # Convert raw data to mg's
        return self._raw_to_mg(raw_bytes[0:2]) - self.acc_offsets[0]

    def get_acc_y(self):
        """
        :return: The current reading for the accelerometer's Y-axis, in mg
        :rtype: int
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTY_L_A, 2)

        # Convert raw data to mg's
        return self._raw_to_mg(raw_bytes[0:2]) - self.acc_offsets[1]

    def get_acc_z(self):
        """
        :return: The current reading for the accelerometer's Z-axis, in mg
        :rtype: int
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTZ_L_A, 2)

        # Convert raw data to mg's
        return self._raw_to_mg(raw_bytes[0:2]) - self.acc_offsets[2]
    
    def get_acc_rates(self):
        """
        :return: the list of readings from the Accelerometer, in mg. The order of the values is x, y, z.
        :rtype: list<int>
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTX_L_A, 6)

        # Convert raw data to mg's
        self.irq_v[0][0] = self._raw_to_mg(raw_bytes[0:2]) - self.acc_offsets[0]
        self.irq_v[0][1] = self._raw_to_mg(raw_bytes[2:4]) - self.acc_offsets[1]
        self.irq_v[0][2] = self._raw_to_mg(raw_bytes[4:6]) - self.acc_offsets[2]

        return list(self.irq_v[0])

    def get_gyro_x_rate(self):
        """
            Individual axis read for the Gyroscope's X-axis, in mdps
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTX_L_G, 2)

        # Convert raw data to mdps
        return self._raw_to_mdps(raw_bytes[0:2]) - self.gyro_offsets[0]

    def get_gyro_y_rate(self):
        """
            Individual axis read for the Gyroscope's Y-axis, in mdps
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTY_L_G, 2)

        # Convert raw data to mdps
        return self._raw_to_mdps(raw_bytes[0:2]) - self.gyro_offsets[1]

    def get_gyro_z_rate(self):
        """
            Individual axis read for the Gyroscope's Z-axis, in mdps
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTZ_L_G, 2)

        # Convert raw data to mdps
        return self._raw_to_mdps(raw_bytes[0:2]) - self.gyro_offsets[2]

    def get_gyro_rates(self):
        """
        Retrieves all three gyroscope axis rates, in millidegrees per second.

        :return: The gyroscope rates in the order [x, y, z], in mdps
        :rtype: list<float>
        """
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTX_L_G, 6)

        # Convert raw data to mdps
        self.irq_v[1][0] = self._raw_to_mdps(raw_bytes[0:2]) - self.gyro_offsets[0]
        self.irq_v[1][1] = self._raw_to_mdps(raw_bytes[2:4]) - self.gyro_offsets[1]
        self.irq_v[1][2] = self._raw_to_mdps(raw_bytes[4:6]) - self.gyro_offsets[2]

        return list(self.irq_v[1])

    def _read_acc_gyro(self):
        # Updates irq_v in place. The timer uses this so that it allocates nothing per tick.
        # Burst read data registers
        raw_bytes = self._getregs(LSM_REG_OUTX_L_G, 12)

        # Convert raw data to mg's and mdps
        self.irq_v[0][0] = self._raw_to_mg(raw_bytes[6:8]) - self.acc_offsets[0]
        self.irq_v[0][1] = self._raw_to_mg(raw_bytes[8:10]) - self.acc_offsets[1]
        self.irq_v[0][2] = self._raw_to_mg(raw_bytes[10:12]) - self.acc_offsets[2]
        self.irq_v[1][0] = self._raw_to_mdps(raw_bytes[0:2]) - self.gyro_offsets[0]
        self.irq_v[1][1] = self._raw_to_mdps(raw_bytes[2:4]) - self.gyro_offsets[1]
        self.irq_v[1][2] = self._raw_to_mdps(raw_bytes[4:6]) - self.gyro_offsets[2]

    def get_acc_gyro_rates(self):
        """
        Get the accelerometer and gyroscope readings together as a 2D list. The first row is
        the acceleration in mg, the second row is the gyroscope rates in mdps; each row is [x, y, z].

        :return: [[acc_x, acc_y, acc_z], [gyro_x, gyro_y, gyro_z]]
        :rtype: list<list<float>>
        """
        self._read_acc_gyro()

        return [list(self.irq_v[0]), list(self.irq_v[1])]
    
    def get_pitch(self):
        """
        Get the pitch of the IMU in degrees. Unbounded in range

        :return: The pitch of the IMU in degrees
        :rtype: float
        """
        return self.running_pitch
    
    def get_yaw(self):
        """
        Get the yaw (heading) of the IMU in degrees. Unbounded in range

        :return: The yaw (heading) of the IMU in degrees
        :rtype: float
        """
        return self.running_yaw
    
    def get_heading(self):
        """
        Get's the heading of the IMU, but bounded between [0, 360)

        :return: The heading of the IMU in degrees, bound between [0, 360)
        :rtype: float
        """
        return self.running_yaw % 360
    
    def get_roll(self):
        """
        Get the roll of the IMU in degrees. Unbounded in range

        :return: The roll of the IMU in degrees
        :rtype: float
        """
        return self.running_roll
    
    def reset_pitch(self):
        """
        Reset the pitch to 0
        """
        self.running_pitch = 0

    def reset_yaw(self):
        """
        Reset the yaw (heading) to 0
        """
        self.running_yaw = 0
    
    def reset_roll(self):
        """
        Reset the roll to 0
        """
        self.running_roll = 0

    def set_pitch(self, pitch):
        """
        Set the pitch to a specific angle in degrees

        :param pitch: The pitch to set the IMU to
        :type pitch: float
        """
        self.running_pitch = pitch

    def set_yaw(self, yaw):
        """
        Set the yaw (heading) to a specific angle in degrees

        :param yaw: The yaw (heading) to set the IMU to
        :type yaw: float
        """
        self.running_yaw = yaw

    def set_roll(self, roll):
        """
        Set the roll to a specific angle in degrees

        :param roll: The roll to set the IMU to
        :type roll: float
        """
        self.running_roll = roll

    def is_at_rest(self):
        """
        Check whether the IMU currently considers the robot to be at rest. While at rest,
        the pitch, yaw and roll are held still and the gyro offsets are corrected.

        :return: True if the robot has been still for long enough to count as at rest
        :rtype: bool
        """
        return self._at_rest

    def is_quiet(self):
        """
        Check whether the robot is still right now. The robot has to stay quiet for
        REST_MIN_TIME seconds before it counts as at rest, so this becomes True first
        and stays True while the robot is at rest.

        :return: True if the latest readings show no movement
        :rtype: bool
        """
        return self._rest_count > 0

    def is_calibrated(self):
        """
        Check whether the gyro offsets are known, either loaded from the board's flash,
        found while the robot was at rest, or set by calibrate().

        :return: True if the gyro offsets are known
        :rtype: bool
        """
        return self._gyro_offsets_valid

    def temperature(self):
        """
        Read the temperature of the LSM6DSO in degrees Celsius

        :return: The temperature of the LSM6DSO in degrees Celsius
        :rtype: float
        """
        # The LSM6DSO's temperature can be read from the OUT_TEMP_L register
        # We use OUT_TEMP_L+1 if OUT_TEMP_L cannot be read
        try:
            return self._int16(self._get2reg(LSM_REG_OUT_TEMP_L))/256 + 25
        except MemoryError:
            return self._temperature_irq()

    def _temperature_irq(self):
        # Helper function for temperature() to read the alternate temperature register
        self._getreg(LSM_REG_OUT_TEMP_L+1)
        if self.rb[0] & 0x80:
            self.rb[0] -= 256
        return self.rb[0] + 25

    def acc_scale(self, value=None):
        """
        Set the accelerometer scale in g. The scale can be:
        '2g', '4g', '8g', or '16g'
        Pass in no parameters to retrieve the current value
        """
        # Get register value
        self.reg_ctrl1_xl_byte[0] = self._getreg(LSM_REG_CTRL1_XL)
        #  Check if the provided value is in the dictionary
        if value not in LSM_ACCEL_FS:
            # Return string representation of this value
            index = list(LSM_ACCEL_FS.values()).index(self.reg_ctrl1_xl_bits.FS_XL)
            return list(LSM_ACCEL_FS.keys())[index]
        else:
            # Set value as requested
            self.reg_ctrl1_xl_bits.FS_XL = LSM_ACCEL_FS[value]
            self._setreg(LSM_REG_CTRL1_XL, self.reg_ctrl1_xl_byte[0])
            # Update scale factor for converting raw data
            self._acc_scale_factor = int(value.rstrip('g')) // 2

    def gyro_scale(self, value=None):
        """
        Set the gyroscope scale in dps. The scale can be:
        '125', '250', '500', '1000', or '2000'
        Pass in no parameters to retrieve the current value
        """
        # Get register value
        self.reg_ctrl2_g_byte[0] = self._getreg(LSM_REG_CTRL2_G)
        #  Check if the provided value is in the dictionary
        if value not in LSM_GYRO_FS:
            # Return string representation of this value
            index = list(LSM_GYRO_FS.values()).index(self.reg_ctrl2_g_bits.FS_G)
            return list(LSM_GYRO_FS.keys())[index]
        else:
            # Set value as requested
            self.reg_ctrl2_g_bits.FS_G = LSM_GYRO_FS[value]
            self._setreg(LSM_REG_CTRL2_G, self.reg_ctrl2_g_byte[0])
            # Update scale factor for converting raw data
            self._gyro_scale_factor = int(value.rstrip('dps')) // 125

    def acc_rate(self, value=None):
        """
        Set the accelerometer rate in Hz. The rate can be:
        '0Hz', '12.5Hz', '26Hz', '52Hz', '104Hz', '208Hz', '416Hz', '833Hz', '1660Hz', '3330Hz', '6660Hz'
        Pass in no parameters to retrieve the current value
        """
        # Get register value
        self.reg_ctrl1_xl_byte[0] = self._getreg(LSM_REG_CTRL1_XL)
        #  Check if the provided value is in the dictionary
        if value not in LSM_ODR:
            # Return string representation of this value
            index = list(LSM_ODR.values()).index(self.reg_ctrl1_xl_bits.ODR_XL)
            return list(LSM_ODR.keys())[index]
        else:
            # Set value as requested
            self.reg_ctrl1_xl_bits.ODR_XL = LSM_ODR[value]
            self._setreg(LSM_REG_CTRL1_XL, self.reg_ctrl1_xl_byte[0])

    def gyro_rate(self, value=None):
        """
        Set the gyroscope rate in Hz. The rate can be:
        '0Hz', '12.5Hz', '26Hz', '52Hz', '104Hz', '208Hz', '416Hz', '833Hz', '1660Hz', '3330Hz', '6660Hz'
        Pass in no parameters to retrieve the current value
        """
        # Get register value
        self.reg_ctrl2_g_byte[0] = self._getreg(LSM_REG_CTRL2_G)
        #  Check if the provided value is in the dictionary
        if value not in LSM_ODR:
            # Return string representation of this value
            index = list(LSM_ODR.values()).index(self.reg_ctrl1_xl_bits.ODR_G)
            return list(LSM_ODR.keys())[index]
        else:
            # Set value as requested
            self.reg_ctrl2_g_bits.ODR_G = LSM_ODR[value]
            self._setreg(LSM_REG_CTRL2_G, self.reg_ctrl2_g_byte[0])

            # Update timer frequency
            self.timer_frequency = int(value.rstrip('Hz'))
            self._start_timer()

    def calibrate(self, calibration_time:float=1, vertical_axis:int= 2):
        """
        Collect readings for [calibration_time] seconds and calibrate the IMU based on those readings
        Do not move the robot during this time
        Assumes the board to be parallel to the ground. Please use the vertical_axis parameter if that is not correct

        Calling this is optional. The gyro offsets are corrected automatically whenever the robot is at rest.

        :param calibration_time: The time in seconds to collect readings for
        :type calibration_time: float
        :param vertical_axis: The axis that is vertical. 0 for X, 1 for Y, 2 for Z
        :type vertical_axis: int
        """
        self._stop_timer()
        self.acc_offsets = [0,0,0]
        self.gyro_offsets = [0,0,0]
        avg_vals = [[0,0,0],[0,0,0]]
        num_vals = 0
        # Wait a bit for sensor to start measuring (data registers may default to something nonsensical)
        time.sleep(.1)
        start_time = time.ticks_ms()
        while time.ticks_ms() < start_time + calibration_time*1000:
            cur_vals = self.get_acc_gyro_rates()
            # Accelerometer averages
            avg_vals[0][0] += cur_vals[0][0]
            avg_vals[0][1] += cur_vals[0][1]
            avg_vals[0][2] += cur_vals[0][2]
            # Gyroscope averages
            avg_vals[1][0] += cur_vals[1][0]
            avg_vals[1][1] += cur_vals[1][1]
            avg_vals[1][2] += cur_vals[1][2]
            # Increment counter and wait for next loop
            num_vals += 1
            time.sleep(1 / self.timer_frequency)

        # Compute averages
        avg_vals[0][0] /= num_vals
        avg_vals[0][1] /= num_vals
        avg_vals[0][2] /= num_vals
        avg_vals[1][0] /= num_vals
        avg_vals[1][1] /= num_vals
        avg_vals[1][2] /= num_vals

        avg_vals[0][vertical_axis] -= 1000 #in mg

        self.acc_offsets = avg_vals[0]
        self.gyro_offsets = avg_vals[1]
        self._gyro_offsets_valid = True
        self._start_timer()

    def _start_timer(self):
        # Rest detection settings, converted from seconds to timer ticks
        freq = self.timer_frequency
        self._rest_lp_gain = min(1.0, 1 / (self.REST_FILTER_TAU * freq))
        self._bias_gain = min(1.0, 1 / (self.BIAS_FILTER_TAU * freq))
        self._rest_gyro_th_sq = self.REST_GYRO_THRESHOLD * self.REST_GYRO_THRESHOLD
        self._rest_acc_th_sq = self.REST_ACC_THRESHOLD * self.REST_ACC_THRESHOLD
        self._rest_ticks = max(1, int(self.REST_MIN_TIME * freq))
        self._save_ticks = max(self._rest_ticks + 1, int(self.OFFSET_SAVE_TIME * freq))
        self._settle_ticks = int(self.STARTUP_SETTLE_TIME * freq) + 1
        self._reset_rest_detection()

        self.update_timer.init(freq=self.timer_frequency, callback=lambda t:self._update_imu_readings())

    def _stop_timer(self):
        self.update_timer.deinit()

    @micropython.native
    def _update_rest_detection(self):
        # Decides whether the robot is at rest, and corrects the gyro offsets while it is.
        # Returns True if the robot is at rest.
        acc = self.irq_v[0]
        gyro = self.irq_v[1]
        offsets = self.gyro_offsets
        gyro_lp = self._rest_gyro_lp
        acc_lp = self._rest_acc_lp

        # Gyro rates without the offsets, so that the filtered value is the bias itself
        gx = gyro[0] + offsets[0]
        gy = gyro[1] + offsets[1]
        gz = gyro[2] + offsets[2]
        ax = acc[0]
        ay = acc[1]
        az = acc[2]

        if self._rest_filter_reset:
            gyro_lp[0] = gx
            gyro_lp[1] = gy
            gyro_lp[2] = gz
            acc_lp[0] = ax
            acc_lp[1] = ay
            acc_lp[2] = az
            self._rest_filter_reset = False
            return False

        # Low-pass filter both sensors
        gain = self._rest_lp_gain
        lx = gyro_lp[0] + gain * (gx - gyro_lp[0])
        ly = gyro_lp[1] + gain * (gy - gyro_lp[1])
        lz = gyro_lp[2] + gain * (gz - gyro_lp[2])
        gyro_lp[0] = lx
        gyro_lp[1] = ly
        gyro_lp[2] = lz
        gx -= lx
        gy -= ly
        gz -= lz
        acc_lp[0] += gain * (ax - acc_lp[0])
        acc_lp[1] += gain * (ay - acc_lp[1])
        acc_lp[2] += gain * (az - acc_lp[2])
        ax -= acc_lp[0]
        ay -= acc_lp[1]
        az -= acc_lp[2]

        # Quiet means that each sample is close to its filtered value, and that the
        # filtered gyro is small enough to be a bias and not a slow steady turn
        max_bias = self.REST_MAX_BIAS
        if (gx*gx + gy*gy + gz*gz >= self._rest_gyro_th_sq
                or ax*ax + ay*ay + az*az >= self._rest_acc_th_sq
                or not -max_bias < lx < max_bias
                or not -max_bias < ly < max_bias
                or not -max_bias < lz < max_bias):
            self._rest_count = 0
            self._at_rest = False
            return False

        count = self._rest_count
        if count < self._save_ticks:
            count += 1
            self._rest_count = count
            if count == self._save_ticks:
                self._request_offset_save()
        if count < self._rest_ticks:
            return False
        self._at_rest = True

        # At rest the filtered gyro is the bias
        if self._gyro_offsets_valid:
            gain = self._bias_gain
            offsets[0] += gain * (lx - offsets[0])
            offsets[1] += gain * (ly - offsets[1])
            offsets[2] += gain * (lz - offsets[2])
        else:
            # First time, nothing to smooth from
            offsets[0] = lx
            offsets[1] = ly
            offsets[2] = lz
            self._gyro_offsets_valid = True
        return True

    def _request_offset_save(self):
        # Called once per rest period. Saves only if the offsets have moved since the last save.
        if self._save_pending:
            return
        offsets = self.gyro_offsets
        gyro_lp = self._rest_gyro_lp
        settled = self.OFFSET_SETTLED_THRESHOLD
        if not (-settled < offsets[0] - gyro_lp[0] < settled
                and -settled < offsets[1] - gyro_lp[1] < settled
                and -settled < offsets[2] - gyro_lp[2] < settled):
            # The offsets are still moving towards the filtered gyro, so wait and look again
            self._rest_count = self._rest_ticks
            return
        saved = self._saved_gyro_offsets
        if saved is not None:
            threshold = self.OFFSET_SAVE_THRESHOLD
            if (-threshold < offsets[0] - saved[0] < threshold
                    and -threshold < offsets[1] - saved[1] < threshold
                    and -threshold < offsets[2] - saved[2] < threshold):
                return
        try:
            # Writing a file is not allowed here, so hand it to the main context
            micropython.schedule(self._save_gyro_offsets_ref, 0)
            self._save_pending = True
        except RuntimeError:
            # Schedule queue is full, the next rest period will try again
            pass

    def _update_imu_readings(self):
        # Called every tick through a callback timer
        self._read_acc_gyro()

        # Ignore the sensor while it settles after a reset or a rate change
        if self._settle_ticks:
            self._settle_ticks -= 1
            return

        # Hold the angles still while the robot is at rest, so that they cannot drift
        if self._update_rest_detection():
            return

        # Flip and swap for NanoXRP
        if self._is_nanoxrp:
            delta_pitch = self.irq_v[1][1] / 1000 / self.timer_frequency
            delta_roll = self.irq_v[1][0] / 1000 / self.timer_frequency
            delta_yaw = -1 * self.irq_v[1][2] / 1000 / self.timer_frequency
        else:
            delta_pitch = self.irq_v[1][0] / 1000 / self.timer_frequency
            delta_roll = self.irq_v[1][1] / 1000 / self.timer_frequency
            delta_yaw = self.irq_v[1][2] / 1000 / self.timer_frequency

        state = disable_irq()
        self.running_pitch += delta_pitch
        self.running_roll += delta_roll
        self.running_yaw += delta_yaw
        enable_irq(state)