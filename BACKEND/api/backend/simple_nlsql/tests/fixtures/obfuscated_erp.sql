CREATE TABLE `hdr_401` (
  `doc_n` int(11) NOT NULL AUTO_INCREMENT,
  `c_id` int(11) DEFAULT NULL,
  `hdr_dt` date DEFAULT NULL,
  PRIMARY KEY (`doc_n`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `lin_402` (
  `ln_n` int(11) NOT NULL AUTO_INCREMENT,
  `doc_n` int(11) NOT NULL,
  `c_id` int(11) DEFAULT NULL,
  `val_amt` decimal(15,2) NOT NULL DEFAULT 0.00,
  `qty_n` int(11) DEFAULT NULL,
  PRIMARY KEY (`ln_n`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `dim_cust_9` (
  `c_id` int(11) NOT NULL AUTO_INCREMENT,
  `lbl` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`c_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
